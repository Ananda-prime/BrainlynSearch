"""Shared runtime state, DB/ES/Redis connections, auth dependencies, and helpers."""

import os
import re
import json
import time
import uuid
import hmac as _hmac
import hashlib as _hashlib
import secrets as _secrets
import sqlite3
import threading
import psycopg2
from contextvars import ContextVar
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, List, Dict, Any

from fastapi import HTTPException, Depends, Request, Response
from fastapi.security import OAuth2PasswordBearer
from elasticsearch import Elasticsearch

from app.core.config import (
    ROOT_DIR,
    FRONTEND_DIR,
    DATA_DIR,
    LOGS_DIR,
    CONTENT_DOCS_DIR,
    SQLITE_DB_PATH,
    DISTRICTS_CACHE_FILE,
    LEGAL_BG_PATH,
    IS_PROD_ENV,
)
from app.core.cache import generate_cache_key, get_cached_result, set_cached_result
from app.services.ecourts_service import LIVE_SYNC_ENABLED
from app.services.geoip_service import (
    extract_client_ip,
    resolve_ip_location,
    format_location_label,
    should_record_heartbeat,
    record_access_event_async,
)

_is_prod_env = IS_PROD_ENV

# Per-request client IP context variable
_CURRENT_REQUEST_IP: ContextVar[Optional[str]] = ContextVar("current_request_ip", default=None)

import secrets as _secrets
import threading as _threading

_PREVIEW_LOCK = _threading.Lock()
_PREVIEW_STORE: Dict[str, dict] = {}          # token -> {created_at, payload, counts, risk_level}
_PREVIEW_IP_HITS: Dict[str, List[float]] = {} # ip -> [timestamps]
_PREVIEW_TTL = 1800.0                         # 30 minutes
_PREVIEW_RATE_LIMIT = 15                      # max 15 preview searches / 60s per IP
_PREVIEW_RATE_WINDOW = 60.0



def _check_public_preview_rate_limit(client_ip: str):
    now = time.time()
    with _PREVIEW_LOCK:
        hits = [t for t in _PREVIEW_IP_HITS.get(client_ip, []) if now - t < _PREVIEW_RATE_WINDOW]
        if len(hits) >= _PREVIEW_RATE_LIMIT:
            raise HTTPException(status_code=429, detail="Too many verification requests. Please wait a minute and try again.")
        hits.append(now)
        _PREVIEW_IP_HITS[client_ip] = hits



_AUTH_RATE_HITS: Dict[str, List[float]] = {}
_OTP_FAIL_COUNTS: Dict[str, int] = {}


def get_trusted_client_ip(request: Request) -> str:
    """
    Returns the trusted client IP for rate-limiting & security telemetry.
    Prefers Nginx's X-Real-IP ($remote_addr) over attacker-spoofable leftmost X-Forwarded-For.
    """
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    if request.client and request.client.host:
        return str(request.client.host).strip()
    return "unknown"


def _record_otp_failure(otp_key: str, max_attempts: int = 5) -> int:
    """Increments failed OTP guesses for otp_key; burns the OTP immediately at max_attempts."""
    with _PREVIEW_LOCK:
        count = _OTP_FAIL_COUNTS.get(otp_key, 0) + 1
        if count >= max_attempts:
            _OTP_FAIL_COUNTS.pop(otp_key, None)
            _delete_otp(otp_key)
            return count
        _OTP_FAIL_COUNTS[otp_key] = count
        return count


def _clear_otp_failures(otp_key: str):
    with _PREVIEW_LOCK:
        _OTP_FAIL_COUNTS.pop(otp_key, None)


def _check_auth_rate_limit(request: Request, bucket: str, max_hits: int, window_sec: float = 60.0):
    """SEC-006: Per-IP sliding-window brute-force limiter for authentication endpoints."""
    client_ip = get_trusted_client_ip(request)
    key = f"{bucket}:{client_ip}"
    now = time.time()
    with _PREVIEW_LOCK:
        hits = [t for t in _AUTH_RATE_HITS.get(key, []) if now - t < window_sec]
        if len(hits) >= max_hits:
            try:
                from app.core.logging import log_security_event
                log_security_event("auth_rate_limited", "WARNING", ip=client_ip, detail=f"bucket={bucket} exceeded {max_hits}/{int(window_sec)}s")
            except Exception:
                pass
            raise HTTPException(status_code=429, detail="Too many authentication attempts. Please wait a minute and try again.")
        hits.append(now)
        _AUTH_RATE_HITS[key] = hits



# Shared thread pool for parallel eCourts API fetches (reused across all requests)
_ecourts_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ecourts-sync")
_prefetch_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="page-prefetch")
_LOCAL_ES_OFFLINE_UNTIL = 0.0

def _prefetch_next_page(params: dict, user: str):
    """Background worker that prefetches the next page into cache so clicking 'Load More' is instant (0ms)."""
    try:
        next_params = dict(params)
        next_params["page"] = int(params.get("page", 1)) + 1
        next_key = generate_cache_key("search", next_params)
        if get_cached_result(next_key):
            return

        next_res = _proxy_to_live_api("/search", next_params, user)
        if next_res and next_res.get("success"):
            set_cached_result(next_key, next_res, ttl_seconds=1800)
            print(f"[Prefetch] Page {next_params['page']} prefetched into memory cache ahead of time!")
    except Exception as e:
        pass



def get_sqlite_conn():
    conn = sqlite3.connect(SQLITE_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

_CRIMINAL_KEYWORDS_REGEX = re.compile(
    r'\b(CRIMINAL|CRA|CRMP|CRMC|BAIL|SPL\.?\s?C|SESSIONS|FIR|POLICE|IPC|BNS|CRPC|BNSS|POCSO|NDPS|SC\/ST|CALENDAR CASE)\b',
    re.IGNORECASE
)
_SERIOUS_CRIMINAL_OVERRIDE_REGEX = re.compile(
    r'\b(IPC|BNS|POCSO|NDPS|SESSIONS|SC\/ST|ARMS ACT|302|304|307|376|406|420|498A|MURDER|RAPE|THEFT|ROBBERY|FRAUD|FORGERY)\b',
    re.IGNORECASE
)
_NON_CRIMINAL_EXEMPT_REGEX = re.compile(
    r'\b(138\s*N\.?I\.?\s*ACT|N\.?I\.?\s*ACT|NEGOTIABLE\s+INSTRUMENT|CHEQUE\s+BOUNCE|MACT|MOTOR\s+ACCIDENT|CHALLAN|TRAFFIC|MUNICIPAL|CONSUMER|NCDRC|SCDRC|DCDRC|JAGRITI|NCLT|ARBITRATION|CIVIL\s+SUIT|FAMILY\s+COURT|DIVORCE|MAINTENANCE|RENT\s+CONTROL|EXECUTION|COMMERCIAL\s+SUIT)\b',
    re.IGNORECASE
)
_PARTY_CRIMINAL_REGEX = re.compile(
    r'\b(STATE OF|STATE VS|POLICE STATION)\b',
    re.IGNORECASE
)

def _is_criminal_record_py(rec: dict) -> bool:
    """
    Classifies a legal record as Criminal (True) or Civil/Commercial (False).
    Exempts commercial/civil magistrate matters (NI Act Sec 138 cheque bounce, MACT, traffic challans,
    consumer complaints, NCLT, arbitration, family/rent disputes) unless serious criminal statutes apply.
    """
    if not rec or not isinstance(rec, dict):
        return False

    ct = str(rec.get("case_type") or rec.get("caseType") or "").strip()
    cn = str(rec.get("case_number") or "").strip()
    p = str(rec.get("party_name") or "").strip()
    court = str(rec.get("establishment_name") or rec.get("court_name") or "").strip()
    acts = str(rec.get("acts_sections") or "")
    combined = f"{ct} {cn} {p} {court} {acts}"

    # Check non-criminal commercial/civil exemptions first (unless serious criminal statute is present)
    if _NON_CRIMINAL_EXEMPT_REGEX.search(combined) and not _SERIOUS_CRIMINAL_OVERRIDE_REGEX.search(combined):
        return False

    if "CRIMINAL" in ct.upper() or _CRIMINAL_KEYWORDS_REGEX.search(ct) or _CRIMINAL_KEYWORDS_REGEX.search(cn):
        return True
    # Bare 'CC' is Criminal ONLY in non-consumer magistrate/district courts
    if ct.upper() == "CC" and not re.search(r'\b(CONSUMER|NCDRC|SCDRC|DCDRC|JAGRITI)\b', combined, re.IGNORECASE):
        return True
    if _PARTY_CRIMINAL_REGEX.search(p):
        return True
    if re.search(r'\b(IPC|BNS|CRPC|BNSS|INDIAN PENAL CODE|CODE OF CRIMINAL PROCEDURE)\b', acts, re.IGNORECASE):
        return True
    return False

def _matches_state_filter(requested_state: Optional[str], rec: dict) -> bool:
    """
    Robust state matching supporting:
      - Variations with/without spaces (e.g. 'tamilnadu' vs 'Tamil Nadu')
      - State code abbreviations (e.g. 'TN' vs 'Tamil Nadu', 'DL' vs 'Delhi')
      - Fallback inspection of court_name / establishment
      - If requested_state is provided, records from non-matching states are excluded
    """
    if not requested_state or not requested_state.strip():
        return True
    if not rec or not isinstance(rec, dict):
        return False
    
    req_clean = re.sub(r'[^a-zA-Z0-9]', '', requested_state.lower().strip())
    if not req_clean:
        return True

    code_to_name = {
        "ap": "andhrapradesh", "ar": "arunachalpradesh", "as": "assam",
        "br": "bihar", "ct": "chhattisgarh", "cg": "chhattisgarh",
        "ga": "goa", "gj": "gujarat", "hr": "haryana",
        "hp": "himachalpradesh", "jh": "jharkhand", "ka": "karnataka",
        "kl": "kerala", "mp": "madhyapradesh", "mh": "maharashtra",
        "mn": "manipur", "ml": "meghalaya", "mz": "mizoram",
        "nl": "nagaland", "od": "odisha", "or": "odisha",
        "pb": "punjab", "rj": "rajasthan", "sk": "sikkim",
        "tn": "tamilnadu", "ts": "telangana", "tr": "tripura",
        "up": "uttarpradesh", "uk": "uttarakhand", "ut": "uttarakhand",
        "wb": "westbengal", "dl": "delhi", "ch": "chandigarh",
        "jk": "jammukashmir", "la": "ladakh", "py": "puducherry"
    }
    name_to_code = {v: k for k, v in code_to_name.items()}

    candidates = {req_clean}
    if req_clean in code_to_name:
        candidates.add(code_to_name[req_clean])
    if req_clean in name_to_code:
        candidates.add(name_to_code[req_clean])

    rec_state_name = re.sub(r'[^a-zA-Z0-9]', '', str(rec.get("state_name") or rec.get("state") or "").lower())
    rec_state_code = re.sub(r'[^a-zA-Z0-9]', '', str(rec.get("state_code") or "").lower())
    rec_court_name = re.sub(r'[^a-zA-Z0-9]', '', str(rec.get("court_name") or rec.get("establishment") or "").lower())

    for c in candidates:
        if c and (c in rec_state_name or (len(rec_state_name) > 0 and rec_state_name in c)):
            return True
        if c and c == rec_state_code:
            return True

    for c in candidates:
        if len(c) >= 4 and c in rec_court_name:
            return True

    return False

def _matches_date_filter(req_date_str: str, rec: dict) -> bool:
    """
    Strict date and registration year matching supporting:
      - Single Year (e.g. '2026', '2023')
      - Year Range (e.g. '2018-2022', '2020 - 2024')
      - Exact Date (e.g. '2026-06-24', '24-06-2026')
    Checks registration_date, date_of_registration, filing_date, decision_date,
    and year indicators in case_number, filing_number, and CNR.
    """
    if not req_date_str or not req_date_str.strip():
        return True
    if not rec or not isinstance(rec, dict):
        return False

    req_str = req_date_str.strip()

    from app.db.query_builder import parse_date_range

    parsed = parse_date_range(req_str)
    start_date, end_date = parsed if parsed else (None, None)

    # 1. Inspect date candidate fields
    date_candidates = [
        str(rec.get("registration_date") or "").strip(),
        str(rec.get("date_of_registration") or "").strip(),
        str(rec.get("filing_date") or "").strip(),
        str(rec.get("decision_date") or "").strip()
    ]

    is_single_year = bool(re.match(r"^\d{4}$", req_str))
    req_year = req_str if is_single_year else None

    for d in date_candidates:
        if not d or d.lower() in ("none", "n/a", "null", ""):
            continue

        # Direct 4-digit year match inside date string
        if req_year:
            years = re.findall(r"\b(19\d\d|20\d\d)\b", d)
            if req_year in years:
                return True

        # Normalize DD-MM-YYYY or DD/MM/YYYY to YYYY-MM-DD
        d_norm = d[:10]
        if re.match(r"^\d{2}-\d{2}-\d{4}$", d_norm):
            p = d_norm.split("-")
            d_norm = f"{p[2]}-{p[1]}-{p[0]}"
        elif re.match(r"^\d{2}/\d{2}/\d{4}$", d_norm):
            p = d_norm.split("/")
            d_norm = f"{p[2]}-{p[1]}-{p[0]}"

        if start_date and end_date and re.match(r"^\d{4}-\d{2}-\d{2}$", d_norm):
            if start_date <= d_norm <= end_date:
                return True

    # 2. If single year was queried (e.g. '2026'), check case_number and CNR as fallback
    if req_year:
        case_no = str(rec.get("case_number") or rec.get("filing_number") or "").strip()
        if f"/{req_year}" in case_no or f"-{req_year}" in case_no or case_no.endswith(req_year):
            return True
        cnr = str(rec.get("cnr") or rec.get("diary_number") or "").strip().upper()
        if len(cnr) >= 16 and cnr[-4:] == req_year:
            return True

    return False

INDIAN_STATES_CANONICAL = {
    "andhra pradesh": "Andhra Pradesh",
    "andhra": "Andhra Pradesh",
    "ap": "Andhra Pradesh",
    "arunachal pradesh": "Arunachal Pradesh",
    "assam": "Assam",
    "bihar": "Bihar",
    "chhattisgarh": "Chhattisgarh",
    "goa": "Goa",
    "gujarat": "Gujarat",
    "haryana": "Haryana",
    "himachal pradesh": "Himachal Pradesh",
    "jharkhand": "Jharkhand",
    "karnataka": "Karnataka",
    "kerala": "Kerala",
    "madhya pradesh": "Madhya Pradesh",
    "maharashtra": "Maharashtra",
    "manipur": "Manipur",
    "meghalaya": "Meghalaya",
    "mizoram": "Mizoram",
    "nagaland": "Nagaland",
    "odisha": "Odisha",
    "orissa": "Odisha",
    "punjab": "Punjab",
    "rajasthan": "Rajasthan",
    "sikkim": "Sikkim",
    "tamil nadu": "Tamil Nadu",
    "tamilnadu": "Tamil Nadu",
    "tn": "Tamil Nadu",
    "telangana": "Telangana",
    "tripura": "Tripura",
    "uttar pradesh": "Uttar Pradesh",
    "up": "Uttar Pradesh",
    "uttarakhand": "Uttarakhand",
    "uttaranchal": "Uttarakhand",
    "west bengal": "West Bengal",
    "bengal": "West Bengal",
    "wb": "West Bengal",
    "delhi": "Delhi",
    "nct of delhi": "Delhi",
    "jammu and kashmir": "Jammu & Kashmir",
    "jammu & kashmir": "Jammu & Kashmir",
    "ladakh": "Ladakh",
    "chandigarh": "Chandigarh",
    "puducherry": "Puducherry",
    "pondicherry": "Puducherry"
}

def normalize_indian_state(state: Optional[str]) -> Optional[str]:
    if not state:
        return None
    raw = str(state).strip()
    cleaned = raw.lower().replace("_", " ").replace("-", " ")
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None
    if cleaned in INDIAN_STATES_CANONICAL:
        return INDIAN_STATES_CANONICAL[cleaned]
    compact = cleaned.replace(" ", "")
    if compact in INDIAN_STATES_CANONICAL:
        return INDIAN_STATES_CANONICAL[compact]
    return cleaned.title()

def generate_search_id() -> str:
    from datetime import datetime as _dt
    return f"SRCH-{_dt.utcnow().strftime('%Y%m%d')}-{_secrets.token_hex(3).upper()}"

def generate_report_id() -> str:
    from datetime import datetime as _dt
    return f"RPT-{_dt.utcnow().strftime('%Y%m%d')}-{_secrets.token_hex(3).upper()}"

def log_query(
    user_email: str, 
    query_type: str, 
    state_name: Optional[str] = None, 
    risk_level: str = "low",
    search_query: Optional[str] = None,
    details: Optional[str] = None,
    case_status: Optional[str] = None,
    ip_address: Optional[str] = None,
    location_label: Optional[str] = None,
    search_id: Optional[str] = None,
    report_id: Optional[str] = None,
):
    resolved_search_id = search_id
    resolved_report_id = report_id
    if not resolved_search_id and query_type not in ("report_generated", "report_downloaded"):
        resolved_search_id = generate_search_id()
    if not resolved_report_id and query_type in ("report_generated", "report_downloaded"):
        resolved_report_id = generate_report_id()
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT tenant_id FROM users WHERE email = ?;", (user_email,))
        row = cur.fetchone()
        tenant_id = row["tenant_id"] if row else None
        
        status_val = case_status or ("pending" if risk_level == "high" else "clear")
        norm_state = normalize_indian_state(state_name) if state_name else None
        effective_ip = ip_address or _CURRENT_REQUEST_IP.get()
        resolved_loc = location_label
        if effective_ip and not resolved_loc:
            try:
                geo = resolve_ip_location(effective_ip, db_path=SQLITE_DB_PATH, redis_client=_get_redis(), allow_network=False)
                resolved_loc = format_location_label(geo)
            except Exception:
                resolved_loc = None
        cur.execute(
            """
            INSERT INTO query_logs (user_email, tenant_id, query_type, state_name, risk_level, search_query, details, case_status, ip_address, location_label, search_id, report_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (user_email, tenant_id, query_type, norm_state, risk_level, search_query, details, status_val, effective_ip, resolved_loc, resolved_search_id, resolved_report_id)
        )
        conn.commit()
    except Exception as e:
        print(f"Error writing query log: {e}")
    finally:
        conn.close()
    return resolved_search_id, resolved_report_id

def init_sqlite_db():
    conn = sqlite3.connect(SQLITE_DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                full_name TEXT,
                is_approved BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        
        # Schema migration: check and add missing columns
        cur.execute("PRAGMA table_info(users);")
        columns = [row[1] for row in cur.fetchall()]
        
        if 'role' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'law_professional';")
        else:
            cur.execute("UPDATE users SET role = 'law_professional' WHERE LOWER(COALESCE(role, '')) IN ('individual', 'user');")
        if 'tenant_id' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN tenant_id TEXT;")
        if 'organization_name' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN organization_name TEXT;")
        if 'organization_domain' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN organization_domain TEXT;")
        if 'subscription_status' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN subscription_status TEXT DEFAULT 'unpurchased';")
            cur.execute("UPDATE users SET subscription_status = 'purchased' WHERE role IN ('super_admin', 'org_admin', 'org_user');")
        if 'signup_ip' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN signup_ip TEXT;")
        if 'signup_location' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN signup_location TEXT;")
        if 'last_login_ip' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN last_login_ip TEXT;")
        if 'last_login_location' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN last_login_location TEXT;")
        if 'last_seen_at' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN last_seen_at TIMESTAMP;")
        if 'plan_tier' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN plan_tier TEXT DEFAULT 'free';")
            cur.execute("UPDATE users SET plan_tier = 'enterprise' WHERE role IN ('super_admin', 'org_admin', 'org_user');")
            cur.execute("UPDATE users SET plan_tier = 'professional' WHERE role IN ('law_professional', 'individual') AND LOWER(COALESCE(subscription_status, '')) IN ('purchased', 'subscribed');")
        if 'subscription_expires_at' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN subscription_expires_at TEXT;")
        if 'monthly_search_quota' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN monthly_search_quota INTEGER;")
        if 'phone' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN phone TEXT;")
        if 'is_available' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN is_available BOOLEAN DEFAULT 1;")
        if 'max_daily_capacity' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN max_daily_capacity INTEGER DEFAULT 150;")
        if 'password_changed_at' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN password_changed_at TIMESTAMP;")
            cur.execute("UPDATE users SET password_changed_at = COALESCE(created_at, CURRENT_TIMESTAMP) WHERE password_changed_at IS NULL;")

        # Legal QC Advocate Verification Tables
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qc_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_code TEXT UNIQUE NOT NULL,
                customer_user_id INTEGER,
                customer_email TEXT NOT NULL,
                customer_name TEXT,
                customer_org_name TEXT,
                source_type TEXT DEFAULT 'single_search',
                search_query TEXT,
                state_name TEXT,
                district_name TEXT,
                similarity_threshold REAL,
                clues_json TEXT,
                total_cases INTEGER DEFAULT 0,
                completed_cases INTEGER DEFAULT 0,
                confirmed_count INTEGER DEFAULT 0,
                false_positive_count INTEGER DEFAULT 0,
                inconclusive_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'queued',
                assigned_admin_email TEXT,
                sla_due_at TIMESTAMP,
                service_mail_sent INTEGER DEFAULT 0,
                customer_mail_sent INTEGER DEFAULT 0,
                verified_report_token TEXT,
                admin_qa_notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP,
                delivered_at TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qc_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                qc_request_id INTEGER NOT NULL,
                advocate_user_id INTEGER NOT NULL,
                advocate_email TEXT NOT NULL,
                advocate_name TEXT,
                slice_index INTEGER DEFAULT 1,
                assigned_count INTEGER DEFAULT 0,
                completed_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'assigned',
                assigned_by TEXT,
                assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                submitted_at TIMESTAMP,
                rework_notes TEXT,
                FOREIGN KEY (qc_request_id) REFERENCES qc_requests(id) ON DELETE CASCADE
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qc_case_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                qc_request_id INTEGER NOT NULL,
                qc_task_id INTEGER,
                advocate_user_id INTEGER,
                advocate_email TEXT,
                subject_name TEXT,
                cnr TEXT,
                case_number TEXT,
                court_name TEXT,
                state_name TEXT,
                district_name TEXT,
                party_name TEXT,
                case_status TEXT,
                similarity_score REAL,
                raw_case_json TEXT,
                verdict TEXT DEFAULT 'pending',
                verification_basis TEXT,
                advocate_remarks TEXT,
                verified_by TEXT,
                verified_at TIMESTAMP,
                FOREIGN KEY (qc_request_id) REFERENCES qc_requests(id) ON DELETE CASCADE,
                FOREIGN KEY (qc_task_id) REFERENCES qc_tasks(id) ON DELETE SET NULL
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qc_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                qc_request_id INTEGER,
                qc_task_id INTEGER,
                actor_email TEXT NOT NULL,
                actor_role TEXT,
                action TEXT NOT NULL,
                details_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qc_own_risk_disclaimers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_email TEXT NOT NULL,
                source_type TEXT DEFAULT 'single_search',
                search_query TEXT,
                matched_count INTEGER DEFAULT 0,
                client_ip TEXT,
                report_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qc_requests_customer ON qc_requests(customer_email, created_at DESC);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qc_tasks_advocate ON qc_tasks(advocate_email, status);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qc_items_task ON qc_case_items(qc_task_id, verdict);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_qc_items_req ON qc_case_items(qc_request_id, verdict);")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_email TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                category TEXT DEFAULT 'qc',
                request_id INTEGER,
                is_read INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_notif_email ON user_notifications(user_email, is_read, created_at DESC);")

        # Create plan_payment_orders table for Professional & Enterprise Razorpay upgrades
        cur.execute("""
            CREATE TABLE IF NOT EXISTS plan_payment_orders (
                order_id TEXT PRIMARY KEY,
                user_email TEXT NOT NULL,
                plan_tier TEXT NOT NULL,
                amount_paise INTEGER NOT NULL,
                currency TEXT DEFAULT 'INR',
                duration_days INTEGER DEFAULT 30,
                status TEXT DEFAULT 'created',
                payment_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                paid_at TIMESTAMP
            );
        """)

        # Create support_inquiries table for Landing Page Assistant leads & support tickets
        cur.execute("""
            CREATE TABLE IF NOT EXISTS support_inquiries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                phone TEXT,
                topic TEXT DEFAULT 'general',
                message TEXT NOT NULL,
                client_ip TEXT,
                status TEXT DEFAULT 'open',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Create ecourts_query_sync_log table for cost-saving Hybrid Sync-TTL tracking
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ecourts_query_sync_log (
                query_key TEXT PRIMARY KEY,
                last_synced_at TEXT NOT NULL,
                hits_count INTEGER DEFAULT 0
            );
        """)

        # Create ecourts_free_sync_usage table for Smart Hybrid unpaid daily caps (per-IP + global)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ecourts_free_sync_usage (
                day_utc TEXT NOT NULL,
                bucket_key TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day_utc, bucket_key)
            );
        """)
            
        # Create query_logs table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS query_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_email TEXT NOT NULL,
                tenant_id TEXT,
                query_type TEXT NOT NULL,
                state_name TEXT,
                risk_level TEXT DEFAULT 'low',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Create IP Geo-Location Cache table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ip_geo_cache (
                ip_address TEXT PRIMARY KEY,
                country TEXT,
                country_code TEXT,
                region TEXT,
                city TEXT,
                latitude REAL,
                longitude REAL,
                timezone TEXT,
                isp TEXT,
                is_private INTEGER DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Create User & Visitor Access Logs table (authenticated + anonymous)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_access_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_email TEXT,
                visitor_id TEXT,
                is_authenticated INTEGER DEFAULT 0,
                tenant_id TEXT,
                event_type TEXT NOT NULL,
                ip_address TEXT NOT NULL,
                country TEXT,
                country_code TEXT,
                region TEXT,
                city TEXT,
                latitude REAL,
                longitude REAL,
                isp TEXT,
                user_agent TEXT,
                device_type TEXT,
                path TEXT,
                referrer TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Add indexes for ultra-fast dashboard queries & metrics
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_tenant ON users(tenant_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_query_logs_email ON query_logs(user_email);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_query_logs_tenant ON query_logs(tenant_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_query_logs_type ON query_logs(query_type);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_query_logs_created ON query_logs(created_at);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_access_logs_email_ts ON user_access_logs(user_email, created_at);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_access_logs_vid_ts ON user_access_logs(visitor_id, created_at);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_access_logs_auth_ts ON user_access_logs(is_authenticated, created_at);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_access_logs_tenant_ts ON user_access_logs(tenant_id, created_at);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_access_logs_ip ON user_access_logs(ip_address);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_access_logs_geo ON user_access_logs(country, region, city);")

        # Schema migration: check and add missing query_logs columns
        cur.execute("PRAGMA table_info(query_logs);")
        ql_columns = [row[1] for row in cur.fetchall()]
        if 'search_query' not in ql_columns:
            cur.execute("ALTER TABLE query_logs ADD COLUMN search_query TEXT;")
        if 'details' not in ql_columns:
            cur.execute("ALTER TABLE query_logs ADD COLUMN details TEXT;")
        if 'case_status' not in ql_columns:
            cur.execute("ALTER TABLE query_logs ADD COLUMN case_status TEXT DEFAULT 'pending';")
        if 'ip_address' not in ql_columns:
            cur.execute("ALTER TABLE query_logs ADD COLUMN ip_address TEXT;")
        if 'location_label' not in ql_columns:
            cur.execute("ALTER TABLE query_logs ADD COLUMN location_label TEXT;")
        if 'search_id' not in ql_columns:
            cur.execute("ALTER TABLE query_logs ADD COLUMN search_id TEXT;")
        if 'report_id' not in ql_columns:
            cur.execute("ALTER TABLE query_logs ADD COLUMN report_id TEXT;")

        # Pay-Per-Search Users Registry (strict unique email <-> mobile binding)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS pps_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                phone TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_login_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        conn.commit()
    except Exception as e:
        print(f"Error initializing SQLite DB: {e}")
    finally:
        conn.close()

init_sqlite_db()

# In-memory OTP fallback store for when Redis is unavailable
# Structure: { "email": { "otp": "123456", "expires": timestamp } }
_otp_memory_store = {}
_redis_available = True  # Circuit-breaker: set False after first Redis failure

def _get_redis():
    """Return the redis_client only if Redis is currently considered available."""
    global _redis_available
    if not _redis_available:
        return None
    try:
        from app.core.cache import redis_client
        return redis_client
    except Exception:
        return None

def _store_otp(email: str, otp: str, ttl: int = 120):
    """Store OTP in Redis if available, else fall back to in-memory dict."""
    global _redis_available
    rc = _get_redis()
    if rc:
        try:
            rc.set(f"otp:{email}", otp, ex=ttl)
            return
        except Exception as redis_err:
            print(f"Redis OTP storage error: {redis_err}")
            _redis_available = False  # Circuit-breaker trips: skip Redis from now on
    # Fallback: in-memory store (instant)
    _otp_memory_store[email] = {"otp": otp, "expires": time.time() + ttl}
    print(f"[OTP MEMORY] Stored OTP for {email} (expires in {ttl}s)")

def _get_otp(email: str):
    """Retrieve OTP from Redis if available, else from in-memory dict."""
    global _redis_available
    rc = _get_redis()
    if rc:
        try:
            val = rc.get(f"otp:{email}")
            if val is not None:
                return val
        except Exception:
            _redis_available = False
    # Fallback: in-memory store
    entry = _otp_memory_store.get(email)
    if entry:
        if time.time() < entry["expires"]:
            return entry["otp"]
        else:
            del _otp_memory_store[email]
    return None

def _delete_otp(email: str):
    """Delete OTP from Redis and/or in-memory store."""
    global _redis_available
    rc = _get_redis()
    if rc:
        try:
            rc.delete(f"otp:{email}")
        except Exception:
            _redis_available = False
    _otp_memory_store.pop(email, None)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)

def get_current_user(request: Request, token: Optional[str] = Depends(oauth2_scheme)):
    actual_token = token
    if not actual_token:
        # SEC-008: Accept JWT via Authorization header or cookie only (never URL ?token= query param)
        actual_token = request.cookies.get("access_token")
        if not actual_token:
            auth_hdr = request.headers.get("Authorization") or request.headers.get("authorization")
            if auth_hdr and auth_hdr.lower().startswith("bearer "):
                actual_token = auth_hdr.split(" ", 1)[1].strip()

    if not actual_token:
        raise HTTPException(
            status_code=401,
            detail="Authentication token is missing",
            headers={"WWW-Authenticate": "Bearer"},
        )
    from app.core.security import decode_access_token
    payload = decode_access_token(actual_token)
    if payload is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    email = payload.get("sub")
    if email is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid token payload",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if payload.get("scope") == "pay_per_search":
        raise HTTPException(
            status_code=403,
            detail="Pay-Per-Search sessions can only access landing page reports. Please sign in with a Professional or Enterprise account.",
        )
    # Throttled activity heartbeat (max once per 5 min per user+IP)
    try:
        client_ip = extract_client_ip(request)
        if should_record_heartbeat(email, client_ip, window_seconds=300):
            record_access_event_async(
                db_path=SQLITE_DB_PATH,
                event_type="activity",
                ip_address=client_ip,
                user_email=email,
                visitor_id=request.cookies.get("wd_vid"),
                is_authenticated=True,
                user_agent=request.headers.get("user-agent"),
                path=request.url.path,
                referrer=request.headers.get("referer"),
                redis_client=_get_redis(),
                update_user_last_seen=True,
            )
    except Exception:
        pass
    return email


def get_current_user_or_pps(request: Request, token: Optional[str] = Depends(oauth2_scheme)):
    """Allows both standard portal users and verified Pay-Per-Search sessions (for /report compliance enrichment)."""
    actual_token = token
    if not actual_token:
        actual_token = request.cookies.get("access_token")
        if not actual_token:
            auth_hdr = request.headers.get("Authorization") or request.headers.get("authorization")
            if auth_hdr and auth_hdr.lower().startswith("bearer "):
                actual_token = auth_hdr.split(" ", 1)[1].strip()
    if not actual_token:
        raise HTTPException(
            status_code=401,
            detail="Authentication token is missing",
            headers={"WWW-Authenticate": "Bearer"},
        )
    from app.core.security import decode_access_token
    payload = decode_access_token(actual_token)
    if payload is None or not payload.get("sub"):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return str(payload.get("sub"))


def get_current_super_admin(email: str = Depends(get_current_user)):
    from app.core.config import SUPER_ADMIN_EMAILS
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "law_professional"
        if role != "super_admin" and email.lower() not in SUPER_ADMIN_EMAILS:
            raise HTTPException(status_code=403, detail="Super Admin access required")
        return email
    finally:
        conn.close()

def get_current_admin_user(email: str = Depends(get_current_user)):
    from app.core.config import SUPER_ADMIN_EMAILS
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "law_professional"
        if role not in ["super_admin", "org_admin"] and email.lower() not in SUPER_ADMIN_EMAILS:
            raise HTTPException(status_code=403, detail="Admin authorization required (Super Admin or Org Admin)")
        return email
    finally:
        conn.close()


def get_current_qc_admin(email: str = Depends(get_current_user)):
    """Allows Super Admin or QC Advocate Admin (internal legal team head)."""
    from app.core.config import SUPER_ADMIN_EMAILS
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "law_professional"
        if role not in ["super_admin", "qc_advocate_admin"] and email.lower() not in SUPER_ADMIN_EMAILS:
            raise HTTPException(status_code=403, detail="Legal QC Admin or Super Admin authorization required")
        return email
    finally:
        conn.close()


def get_current_qc_advocate(email: str = Depends(get_current_user)):
    """Allows Super Admin, QC Advocate Admin, or QC Advocate User."""
    from app.core.config import SUPER_ADMIN_EMAILS
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "law_professional"
        if role not in ["super_admin", "qc_advocate_admin", "qc_advocate_user"] and email.lower() not in SUPER_ADMIN_EMAILS:
            raise HTTPException(status_code=403, detail="Legal QC Advocate authorization required")
        return email
    finally:
        conn.close()

# ──────────────────────────────────────────────────────────────────────────────
# Strict Server-Side Paywall & Anti-Leakage Enforcement (Zero-Data-Exposure)
# ──────────────────────────────────────────────────────────────────────────────
from app.core.config import SUPER_ADMIN_EMAILS as _PAID_ADMIN_EMAILS


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _get_pricing_config() -> dict:
    """Reads all plan prices, quotas, and duration dynamically from .env."""
    report_price = max(1, _env_int("REPORT_PRICE_INR", 299))
    pro_price = max(1, _env_int("PRO_PLAN_PRICE_INR", 4999))
    pro_quota = max(0, _env_int("PRO_PLAN_MONTHLY_QUOTA", 50))
    ent_price = max(0, _env_int("ENTERPRISE_PLAN_PRICE_INR", 19999))
    ent_quota = max(0, _env_int("ENTERPRISE_PLAN_MONTHLY_QUOTA", 0))  # 0 = unlimited
    duration_days = max(1, _env_int("PLAN_DURATION_DAYS", 30))
    rzp_configured = bool((os.getenv("RAZORPAY_KEY_ID") or "").strip() and (os.getenv("RAZORPAY_KEY_SECRET") or "").strip())
    return {
        "currency": "INR",
        "currency_symbol": "₹",
        "report_price_inr": report_price,
        "pro_price_inr": pro_price,
        "pro_monthly_quota": pro_quota,
        "enterprise_price_inr": ent_price,
        "enterprise_monthly_quota": ent_quota,
        "plan_duration_days": duration_days,
        "razorpay_configured": rzp_configured,
    }


def _get_monthly_search_usage(email: Optional[str]) -> int:
    """Returns count of interactive/batch searches by this user in the current UTC month."""
    if not email:
        return 0
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM query_logs
            WHERE LOWER(user_email) = LOWER(?)
              AND query_type IN ('interactive_search', 'batch_search')
              AND strftime('%Y-%m', created_at) = strftime('%Y-%m', 'now');
            """,
            (email.strip().lower(),),
        )
        row = cur.fetchone()
        return int(row["cnt"] or 0) if row else 0
    except Exception:
        return 0
    finally:
        conn.close()


def _is_subscription_expired(expires_at: Optional[str]) -> bool:
    if not expires_at:
        return False
    try:
        from datetime import datetime as _dt, timezone as _tz
        dt = _dt.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_tz.utc)
        return dt < _dt.now(_tz.utc)
    except Exception:
        return False


def _activate_user_plan(email: str, plan_tier: str, duration_days: Optional[int] = None) -> dict:
    """Activates a user's Professional or Enterprise plan in SQLite and returns updated state."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    cfg = _get_pricing_config()
    clean_plan = (plan_tier or "professional").strip().lower()
    if clean_plan not in ("professional", "enterprise"):
        clean_plan = "professional"
    days = duration_days if (duration_days and duration_days > 0) else cfg["plan_duration_days"]
    quota = cfg["pro_monthly_quota"] if clean_plan == "professional" else cfg["enterprise_monthly_quota"]

    now_utc = _dt.now(_tz.utc)
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, email, full_name, role, tenant_id, organization_name, subscription_expires_at FROM users WHERE LOWER(email) = LOWER(?);",
            (email.strip().lower(),),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User account not found.")

        base_dt = now_utc
        existing_exp = row["subscription_expires_at"]
        if existing_exp:
            try:
                parsed = _dt.fromisoformat(str(existing_exp).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=_tz.utc)
                if parsed > now_utc:
                    base_dt = parsed
            except Exception:
                pass

        new_expires_at = (base_dt + _td(days=days)).isoformat()
        cur.execute(
            """
            UPDATE users
            SET subscription_status = 'subscribed',
                plan_tier = ?,
                monthly_search_quota = ?,
                subscription_expires_at = ?
            WHERE id = ?;
            """,
            (clean_plan, quota, new_expires_at, row["id"]),
        )
        conn.commit()
        return {
            "email": row["email"],
            "full_name": row["full_name"],
            "role": row["role"] or "law_professional",
            "tenant_id": row["tenant_id"],
            "organization_name": row["organization_name"],
            "subscription_status": "subscribed",
            "plan_tier": clean_plan,
            "monthly_search_quota": quota,
            "subscription_expires_at": new_expires_at,
        }
    finally:
        conn.close()


def _check_monthly_search_quota(email: Optional[str]):
    """Enforces monthly search quota for Professional (or quota-capped) plans."""
    if not email:
        return
    em = email.strip().lower()
    if em in _PAID_ADMIN_EMAILS or em == "public_preview@watchdog.ai":
        return
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role, subscription_status, plan_tier, monthly_search_quota, subscription_expires_at FROM users WHERE LOWER(email) = LOWER(?);",
            (em,),
        )
        row = cur.fetchone()
    except Exception:
        row = None
    finally:
        conn.close()

    if not row:
        return
    role = (row["role"] or "law_professional").lower()
    if role == "super_admin":
        return
    sub = (row["subscription_status"] or "unpurchased").strip().lower()
    if sub not in ("purchased", "subscribed"):
        return  # Free trial users get redacted preview results
    if _is_subscription_expired(row["subscription_expires_at"]):
        return  # Expired subscriptions fall back to redacted preview

    plan_tier = (row["plan_tier"] or ("enterprise" if role in ("org_admin", "org_user") else "professional")).lower()
    cfg = _get_pricing_config()
    quota = row["monthly_search_quota"]
    if quota is None:
        quota = cfg["pro_monthly_quota"] if plan_tier == "professional" else cfg["enterprise_monthly_quota"]
    if quota and int(quota) > 0:
        used = _get_monthly_search_usage(em)
        if used >= int(quota):
            raise HTTPException(
                status_code=429,
                detail=f"Monthly {plan_tier.title()} plan quota reached ({used}/{int(quota)} searches used this month). Upgrade to Enterprise for unlimited searches."
            )


def _is_paid_user(email: Optional[str]) -> bool:
    """Returns True ONLY for active paid/subscribed users, org members, or admins."""
    if not email:
        return False
    em = email.strip().lower()
    if em in _PAID_ADMIN_EMAILS:
        return True
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, subscription_status, subscription_expires_at FROM users WHERE LOWER(email) = LOWER(?);", (em,))
        row = cur.fetchone()
        if not row:
            # Allow Pay-Per-Search users who have purchased at least 1 report to view full AML/MCA/Tribunal
            # screening sections inside their unlocked /report view
            cur.execute("SELECT 1 FROM pps_users WHERE LOWER(email) = LOWER(?) LIMIT 1;", (em,))
            if cur.fetchone():
                cur.execute(
                    "SELECT 1 FROM query_logs WHERE LOWER(user_email) = LOWER(?) AND query_type = 'paid_report_unlock' LIMIT 1;",
                    (em,),
                )
                if cur.fetchone():
                    return True
                with _PREVIEW_LOCK:
                    if any(str(r.get("email") or "").strip().lower() == em for r in _PAID_REPORTS_STORE.values()):
                        return True
                # Also check PostgreSQL lexisearch.paid_reports (survives server restarts & fresh SQLite DBs)
                try:
                    from app.db.postgres import get_pg_conn
                    from app.core.crypto import blind_index

                    with get_pg_conn() as pg_conn:
                        if pg_conn is not None:
                            with pg_conn.cursor() as pg_cur:
                                pg_cur.execute(
                                    "SELECT 1 FROM lexisearch.paid_reports WHERE buyer_email_idx = %s LIMIT 1;",
                                    (blind_index(em),),
                                )
                                if pg_cur.fetchone():
                                    return True
                except Exception:
                    pass
            return False
        role = (row["role"] or "law_professional").lower()
        sub = (row["subscription_status"] or "").strip().lower()
        if role == "super_admin":
            return True
        if _is_subscription_expired(row["subscription_expires_at"]):
            return False
        return role in ("org_admin", "org_user") or sub in ("purchased", "subscribed")
    except Exception:
        return False
    finally:
        conn.close()

def _require_paid_user(email: str):
    if not _is_paid_user(email):
        raise HTTPException(
            status_code=402,
            detail="Payment required. Upgrade to Watch Dog AI Pro or purchase a certified report to access full records."
        )


# ──────────────────────────────────────────────────────────────────────────────
# Anti-Scraping Per-Minute Burst Rate Limiter (Search & Case Report endpoints)
# ──────────────────────────────────────────────────────────────────────────────
from collections import deque as _deque
_API_BURST_LOCK = threading.Lock()
_API_BURST_WINDOWS: Dict[str, Any] = {}


def _check_api_burst_rate_limit(actor: Optional[str], bucket: str, max_hits: int, window_sec: float = 60.0):
    """Thread-safe sliding-window per-minute burst limiter to block automated scraping."""
    if max_hits <= 0:
        return
    em = (actor or "anon").strip().lower()
    if em in _PAID_ADMIN_EMAILS or em == "public_preview@watchdog.ai":
        return
    client_ip = _CURRENT_REQUEST_IP.get() or "unknown"
    key = f"{bucket}:{em}:{client_ip}"
    now = time.time()
    with _API_BURST_LOCK:
        dq = _API_BURST_WINDOWS.get(key)
        if dq is None:
            dq = _deque()
            _API_BURST_WINDOWS[key] = dq
        cutoff = now - window_sec
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= max_hits:
            raise HTTPException(
                status_code=429,
                detail=f"Too many requests. Please wait a moment before running more {bucket.replace('_', ' ')} queries (limit: {max_hits}/min)."
            )
        dq.append(now)


# ──────────────────────────────────────────────────────────────────────────────
# Cost-Saving Hybrid eCourts Sync-TTL Helpers (Paid-Only + Automatic TTL Refresh)
# ──────────────────────────────────────────────────────────────────────────────
def _normalize_sync_query_key(query_term: str, is_petitioner: bool = False, is_respondent: bool = False) -> str:
    clean = re.sub(r"\s+", " ", (query_term or "").strip().lower())
    return f"{clean}|p{int(bool(is_petitioner))}r{int(bool(is_respondent))}"


def _is_historical_only_date_filter(registration_date: Optional[str]) -> bool:
    """Returns True if registration_date explicitly targets older years (< current_year - 1)."""
    if not registration_date:
        return False
    years = [int(y) for y in re.findall(r"\b(19\d{2}|20\d{2})\b", str(registration_date))]
    if not years:
        return False
    from datetime import datetime as _dt, timezone as _tz
    cutoff_year = _dt.now(_tz.utc).year - 1
    return max(years) < cutoff_year


_FREE_SYNC_BUDGET_LOCK = threading.Lock()
_GENERIC_JUNK_QUERIES = {
    "test", "testing", "sample", "demo", "asdf", "qwerty", "admin", "user",
    "abc", "abcd", "xyz", "hello", "world", "india", "case", "court", "name",
}
_CNR_PATTERN = re.compile(r"^[A-Z]{4}[0-9A-Z]{6,16}$")


def _is_qualified_unpaid_live_query(query_term: str, is_cnr: bool = False) -> bool:
    """
    Filters out junk/single-word generic queries from burning unpaid live eCourts API credits.
    Allows:
      - Any valid CNR number
      - Multi-word names (e.g. 'Rajesh Kumar')
      - Single-word queries only when ECOURTS_FREE_REQUIRE_MULTIWORD=false (and len >= 5)
    """
    cleaned = re.sub(r"\s+", " ", (query_term or "").strip())
    if not cleaned:
        return False
    upper_compact = re.sub(r"[^A-Z0-9]", "", cleaned.upper())
    if is_cnr or _CNR_PATTERN.match(upper_compact):
        return len(upper_compact) >= 5

    tokens = [t for t in re.split(r"[^a-zA-Z0-9]+", cleaned) if len(t) >= 2]
    if not tokens:
        return False
    if len(tokens) == 1 and tokens[0].lower() in _GENERIC_JUNK_QUERIES:
        return False

    require_multiword = (os.getenv("ECOURTS_FREE_REQUIRE_MULTIWORD", "true") or "true").strip().lower() in ("1", "true", "yes")
    if require_multiword:
        return len(tokens) >= 2
    return len(cleaned) >= 5


def _reserve_unpaid_live_sync_slot(client_ip: str) -> tuple:
    """
    Atomically checks and reserves 1 unpaid live-sync slot for today (UTC) against:
      1. Global daily unpaid budget (ECOURTS_FREE_GLOBAL_DAILY_BUDGET, default 200; 0 = unlimited)
      2. Per-IP daily unpaid limit (ECOURTS_FREE_PER_IP_DAILY_LIMIT, default 3; 0 = unlimited)
    Returns (allowed: bool, reason: str).
    """
    global_limit = max(0, _env_int("ECOURTS_FREE_GLOBAL_DAILY_BUDGET", 200))
    ip_limit = max(0, _env_int("ECOURTS_FREE_PER_IP_DAILY_LIMIT", 3))
    if global_limit == 0 and ip_limit == 0:
        return True, "unpaid_uncapped"

    day_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ip_bucket = f"ip:{(client_ip or 'unknown').strip()}"

    with _FREE_SYNC_BUDGET_LOCK:
        conn = get_sqlite_conn()
        try:
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ecourts_free_sync_usage (
                    day_utc TEXT NOT NULL,
                    bucket_key TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day_utc, bucket_key)
                );
            """)

            if global_limit > 0:
                cur.execute(
                    "SELECT count FROM ecourts_free_sync_usage WHERE day_utc = ? AND bucket_key = '__global__';",
                    (day_utc,),
                )
                row = cur.fetchone()
                global_used = int(row["count"]) if row else 0
                if global_used >= global_limit:
                    return False, f"unpaid_global_budget_exhausted_{global_limit}"

            if ip_limit > 0:
                cur.execute(
                    "SELECT count FROM ecourts_free_sync_usage WHERE day_utc = ? AND bucket_key = ?;",
                    (day_utc, ip_bucket),
                )
                row = cur.fetchone()
                ip_used = int(row["count"]) if row else 0
                if ip_used >= ip_limit:
                    return False, f"unpaid_ip_limit_exhausted_{ip_limit}"

            # Reserve slot in both counters
            for bucket in ("__global__", ip_bucket):
                cur.execute(
                    """
                    INSERT INTO ecourts_free_sync_usage (day_utc, bucket_key, count)
                    VALUES (?, ?, 1)
                    ON CONFLICT(day_utc, bucket_key) DO UPDATE SET count = count + 1;
                    """,
                    (day_utc, bucket),
                )
            conn.commit()
            return True, "unpaid_budget_reserved"
        except Exception as budget_err:
            print(f"[eCourts Budget Warning] Counter check failed (allowing fallback): {budget_err}")
            return True, "unpaid_budget_fallback"
        finally:
            conn.close()


def _should_trigger_ecourts_live_sync(
    query_term: Optional[str],
    current_user: Optional[str],
    log_query_type: Optional[str],
    is_petitioner: bool = False,
    is_respondent: bool = False,
    registration_date: Optional[str] = None,
    is_cnr: bool = False,
):
    """
    Smart Hybrid eCourts live-sync gate:
      1. Paid-only gate (when ECOURTS_SYNC_PAID_USERS_ONLY=true): skips Landing Preview & Free Trial.
      2. Historical-year shortcut: skips live API for old historical year filters (< current_year - 1).
      3. Automatic Sync-TTL: skips live API if this normalized query was already synced within
         ECOURTS_QUERY_SYNC_TTL_DAYS (default 7 days); refreshes automatically once expired.
      4. Smart Hybrid unpaid guardrails (when ECOURTS_SYNC_PAID_USERS_ONLY=false and caller is unpaid):
         - Query quality filter (CNR or 2+ words)
         - Per-IP daily cap (ECOURTS_FREE_PER_IP_DAILY_LIMIT, default 3/day)
         - Global unpaid daily budget (ECOURTS_FREE_GLOBAL_DAILY_BUDGET, default 200/day)
         Paid users & paid_report_unlock are NEVER capped.
    Returns (should_sync: bool, reason: str, query_key: Optional[str]).
    """
    if not LIVE_SYNC_ENABLED or not query_term:
        return False, "disabled", None

    is_paid_unlock = (log_query_type == "paid_report_unlock")
    is_paid_caller = is_paid_unlock or (
        bool(current_user)
        and current_user != "public_preview@watchdog.ai"
        and _is_paid_user(current_user)
    )

    paid_only = (os.getenv("ECOURTS_SYNC_PAID_USERS_ONLY", "true") or "true").strip().lower() in ("1", "true", "yes")
    if paid_only and not is_paid_caller:
        return False, "unpaid_tier_db_only", None

    if _is_historical_only_date_filter(registration_date):
        return False, "historical_year_filter", None

    query_key = _normalize_sync_query_key(query_term, is_petitioner, is_respondent)
    ttl_days = max(0, _env_int("ECOURTS_QUERY_SYNC_TTL_DAYS", 7))
    if ttl_days > 0:
        conn = get_sqlite_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT last_synced_at FROM ecourts_query_sync_log WHERE query_key = ?;", (query_key,))
            row = cur.fetchone()
            if row and row["last_synced_at"]:
                from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                last_dt = _dt.fromisoformat(str(row["last_synced_at"]).replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=_tz.utc)
                if (_dt.now(_tz.utc) - last_dt) < _td(days=ttl_days):
                    return False, f"within_ttl_{ttl_days}d", query_key
        except Exception:
            pass
        finally:
            conn.close()

    # Smart Hybrid guardrails for unpaid / public preview callers only
    if not is_paid_caller:
        if not _is_qualified_unpaid_live_query(query_term, is_cnr=is_cnr):
            return False, "unpaid_low_quality_query", query_key
        client_ip = _CURRENT_REQUEST_IP.get() or "unknown"
        allowed, budget_reason = _reserve_unpaid_live_sync_slot(client_ip)
        if not allowed:
            return False, budget_reason, query_key
        return True, f"sync_due_{budget_reason}", query_key

    return True, "sync_due", query_key


def _record_ecourts_query_sync(query_key: Optional[str], hits_count: int = 0):
    """Records successful eCourts live sync timestamp in SQLite for automatic Sync-TTL."""
    if not query_key:
        return
    from datetime import datetime as _dt, timezone as _tz
    now_iso = _dt.now(_tz.utc).isoformat()
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO ecourts_query_sync_log (query_key, last_synced_at, hits_count)
            VALUES (?, ?, ?)
            ON CONFLICT(query_key) DO UPDATE SET
                last_synced_at = excluded.last_synced_at,
                hits_count = excluded.hits_count;
            """,
            (query_key, now_iso, int(hits_count or 0)),
        )
        conn.commit()
    except Exception as e:
        print(f"[eCourts Sync-TTL] Failed to record sync timestamp: {e}")
    finally:
        conn.close()

def _mask_text_hint(val: Optional[str]) -> str:
    if not val:
        return "••••••••"
    parts = [p for p in str(val).strip().split() if p]
    if not parts:
        return "••••••••"
    return " ".join((p[0] + "••••") if len(p) > 1 else "••" for p in parts[:3])

def _redact_record_for_unpaid(rec: dict) -> dict:
    """Server-side redaction: strips ALL identifiable case data before sending to unpaid accounts."""
    return {
        "locked": True,
        "party_name": _mask_text_hint(rec.get("party_name")),
        "cnr": "LOCKED",
        "case_number": "LOCKED",
        "diary_number": "LOCKED",
        "case_type": "LOCKED",
        "case_status": "LOCKED",
        "status": "LOCKED",
        "state": rec.get("state") or "India",
        "district": "Locked",
        "court_type": rec.get("court_type") or "district",
        "source_index": rec.get("source_index") or "court_records",
        "establishment_name": "Locked — Purchase Report to Reveal",
        "court_name": "Locked — Purchase Report to Reveal",
        "registration_date": "Locked",
        "date_of_registration": "Locked",
        "next_hearing_date": "Locked",
        "filing_date": "Locked",
        "disposal_nature": "Locked",
        "petitioner": "Locked",
        "respondent": "Locked",
        "acts_sections": [],
        "match_score": rec.get("match_score"),
        "confidence": rec.get("confidence"),
    }

def _apply_paywall_redaction(resp: dict, current_user: str) -> dict:
    """Guarantees ZERO sensitive case details leave the server for unpaid/free accounts."""
    if not isinstance(resp, dict):
        return resp
    if current_user == "public_preview@watchdog.ai" or _is_paid_user(current_user):
        return resp
    safe = dict(resp)
    raw_rows = resp.get("data") or []
    safe["data"] = [_redact_record_for_unpaid(r) for r in raw_rows]
    safe["paywall_redacted"] = True
    return safe



# Configuration
ES_URL = os.getenv("ES_URL", "http://localhost:9201")
PG_URL = os.getenv("DATABASE_URL")
INDEX_PATTERN = "court_records,high_court_records,supreme_court_records,ecourts_live_records"

# Map ES indices back to Postgres tables for hydration
TABLE_MAPPING = {
    "court_records": "lexisearch.court_records",
    "high_court_records": "lexisearch.high_court_records",
    "supreme_court_records": "lexisearch.supreme_court_records",
    "ecourts_live_records": "lexisearch.ecourts_live_records"
}

_ES_REQUEST_TIMEOUT = float(os.getenv("ES_REQUEST_TIMEOUT", "10.0"))
es = Elasticsearch(ES_URL, request_timeout=_ES_REQUEST_TIMEOUT, max_retries=1)

def get_db_connection():
    conn_str = PG_URL
    if not conn_str:
        return None
    if conn_str.startswith("postgres://"):
        conn_str = conn_str.replace("postgres://", "postgresql://", 1)
    try:
        from urllib.parse import urlparse
        url = urlparse(conn_str)
        
        # Explicit connection arguments force libpq to ignore shell/env overrides
        conn_kwargs = {
            "user": url.username,
            "password": url.password,
            "host": url.hostname,
            "port": url.port or 5432,
            "database": url.path.lstrip('/'),
            "sslmode": "require"
        }
        return psycopg2.connect(**conn_kwargs)
    except Exception as e:
        print(f"DB Connection Error: {e}")
        return None

_LIVE_PROXY_OFFLINE_UNTIL = 0.0

CANONICAL_STATES_MAP = {
    "andhrapradesh": "Andhra Pradesh", "ap": "Andhra Pradesh",
    "arunachalpradesh": "Arunachal Pradesh", "ar": "Arunachal Pradesh",
    "assam": "Assam", "as": "Assam",
    "bihar": "Bihar", "br": "Bihar",
    "chhattisgarh": "Chhattisgarh", "ct": "Chhattisgarh", "cg": "Chhattisgarh",
    "goa": "Goa", "ga": "Goa",
    "gujarat": "Gujarat", "gj": "Gujarat",
    "haryana": "Haryana", "hr": "Haryana",
    "himachalpradesh": "Himachal Pradesh", "hp": "Himachal Pradesh",
    "jharkhand": "Jharkhand", "jh": "Jharkhand",
    "karnataka": "Karnataka", "ka": "Karnataka",
    "kerala": "Kerala", "kl": "Kerala",
    "madhyapradesh": "Madhya Pradesh", "mp": "Madhya Pradesh",
    "maharashtra": "Maharashtra", "mh": "Maharashtra",
    "manipur": "Manipur", "mn": "Manipur",
    "meghalaya": "Meghalaya", "ml": "Meghalaya",
    "mizoram": "Mizoram", "mz": "Mizoram",
    "nagaland": "Nagaland", "nl": "Nagaland",
    "odisha": "Odisha", "or": "Odisha",
    "punjab": "Punjab", "pb": "Punjab",
    "rajasthan": "Rajasthan", "rj": "Rajasthan",
    "sikkim": "Sikkim", "sk": "Sikkim",
    "tamilnadu": "Tamil Nadu", "tn": "Tamil Nadu",
    "telangana": "Telangana", "ts": "Telangana",
    "tripura": "Tripura", "tr": "Tripura",
    "uttarpradesh": "Uttar Pradesh", "up": "Uttar Pradesh",
    "uttarakhand": "Uttarakhand", "uk": "Uttarakhand", "ut": "Uttarakhand",
    "westbengal": "West Bengal", "wb": "West Bengal",
    "delhi": "Delhi", "dl": "Delhi",
    "chandigarh": "Chandigarh", "ch": "Chandigarh",
    "jammukashmir": "Jammu and Kashmir", "jk": "Jammu and Kashmir",
    "ladakh": "Ladakh", "la": "Ladakh",
    "puducherry": "Puducherry", "py": "Puducherry"
}

def _proxy_to_live_api(endpoint: str, payload: dict, user_email: Optional[str] = None) -> Optional[dict]:
    """Fallback helper to proxy requests to live server ONLY when explicitly opted in via ENABLE_DEV_LIVE_PROXY=true."""
    global _LIVE_PROXY_OFFLINE_UNTIL
    if os.getenv("ENABLE_DEV_LIVE_PROXY", "false").strip().lower() not in ("true", "1", "yes"):
        return None  # SEC-012: Disabled by default so local JWTs are never sent to external hosts
    is_prod = os.getenv("NODE_ENV", "development").lower() in ["production", "prod"]
    if is_prod:
        return None  # Never proxy when running on the production VM

    # Circuit breaker: If live proxy recently timed out, skip immediately to prevent request blocking
    now = time.time()
    if now < _LIVE_PROXY_OFFLINE_UNTIL:
        return None

    try:
        from app.core.security import create_access_token
        import urllib.request
        import json
        
        # Prepare payload with canonical state name normalization for live Elasticsearch query
        payload_copy = dict(payload)
        if payload_copy.get("state"):
            clean_st = re.sub(r'[^a-zA-Z0-9]', '', str(payload_copy["state"]).lower())
            if clean_st in CANONICAL_STATES_MAP:
                payload_copy["state"] = CANONICAL_STATES_MAP[clean_st]

        live_base = (os.getenv("LIVE_API_BASE_URL") or "").strip().rstrip("/")
        if not live_base:
            return None
        token = create_access_token({"sub": user_email or "dev_user"})
        url = f"{live_base}{endpoint}"
        req_obj = urllib.request.Request(
            url,
            data=json.dumps(payload_copy).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "WatchDogAI-DevProxy/1.0",
            }
        )
        print(f"[DEV FALLBACK] Local ES unreachable. Forwarding {endpoint} to live server ({url})...")
        with urllib.request.urlopen(req_obj, timeout=12.0) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception as proxy_err:
        from app.core.logging_config import get_logger
        get_logger("watchdog.proxy").warning(
            f"LIVE PROXY FALLBACK FAILED for {endpoint}: {proxy_err}",
            extra={"event": "live_proxy_failed"},
        )
        print(f"[LIVE PROXY FALLBACK FAILED] {proxy_err}. Circuit breaker active for 60s.")
        _LIVE_PROXY_OFFLINE_UNTIL = time.time() + 60.0
    return None



_ALL_INDIAN_STATES_LIST = [
    "Andaman and Nicobar Islands",
    "Andhra Pradesh",
    "Arunachal Pradesh",
    "Assam",
    "Bihar",
    "Chandigarh",
    "Chhattisgarh",
    "Dadra and Nagar Haveli and Daman and Diu",
    "Delhi",
    "Goa",
    "Gujarat",
    "Haryana",
    "Himachal Pradesh",
    "Jammu and Kashmir",
    "Jharkhand",
    "Karnataka",
    "Kerala",
    "Ladakh",
    "Lakshadweep",
    "Madhya Pradesh",
    "Maharashtra",
    "Manipur",
    "Meghalaya",
    "Mizoram",
    "Nagaland",
    "Odisha",
    "Puducherry",
    "Punjab",
    "Rajasthan",
    "Sikkim",
    "Tamil Nadu",
    "Telangana",
    "Tripura",
    "Uttar Pradesh",
    "Uttarakhand",
    "West Bengal",
]

_FALLBACK_DISTRICTS_MAP: Dict[str, List[str]] = {
    "delhi": [
        "Central", "East", "New Delhi", "North", "North East",
        "North West", "Shahdara", "South", "South East", "South West", "West",
    ],
}

_DISTRICTS_CACHE_FILE = DISTRICTS_CACHE_FILE
_DISTRICTS_MEMORY_CACHE: Dict[str, List[str]] = {}
if os.path.exists(_DISTRICTS_CACHE_FILE):
    try:
        with open(_DISTRICTS_CACHE_FILE, "r", encoding="utf-8") as _dcf:
            _loaded_dc = json.load(_dcf)
            if isinstance(_loaded_dc, dict):
                _DISTRICTS_MEMORY_CACHE.update(_loaded_dc)
    except Exception as _dc_err:
        print(f"[Locations Cache Warning] Could not load districts_cache.json: {_dc_err}")






# ──────────────────────────────────────────────────────────────────────────────
# Razorpay Payment Gateway (Server-Side Order Creation + HMAC-SHA256 Verification)
# Configure RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET in .env
# ──────────────────────────────────────────────────────────────────────────────
import hmac as _hmac
import hashlib as _hashlib

_PAYMENT_ORDERS: Dict[str, dict] = {}  # In-memory mirror backed by PostgreSQL lexisearch.payment_orders
_PAYMENT_TABLE_READY = False
_PAID_REPORTS_TABLE_READY = False
_PAID_REPORTS_STORE: Dict[str, dict] = {}  # In-memory mirror backed by PostgreSQL lexisearch.paid_reports
_PPS_OTP_META: Dict[str, dict] = {}


def get_pps_user(request: Request) -> dict:
    """Authenticates a scoped Pay-Per-Search OTP JWT from Authorization header or pps_access_token cookie."""
    actual_token = None
    auth_hdr = request.headers.get("Authorization") or request.headers.get("authorization")
    if auth_hdr and auth_hdr.lower().startswith("bearer "):
        actual_token = auth_hdr.split(" ", 1)[1].strip()
    if not actual_token:
        actual_token = request.cookies.get("pps_access_token")
    if not actual_token:
        raise HTTPException(
            status_code=401,
            detail="Please verify your email and mobile number via OTP to continue.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    from app.core.security import decode_access_token
    payload = decode_access_token(actual_token)
    if not payload or payload.get("scope") != "pay_per_search" or not payload.get("sub"):
        raise HTTPException(
            status_code=401,
            detail="Your OTP session has expired. Please verify your email and mobile number again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return {
        "email": str(payload.get("sub")).strip().lower(),
        "phone": str(payload.get("phone") or "").strip(),
    }


def _ensure_paid_reports_table(cur):
    global _PAID_REPORTS_TABLE_READY
    if _PAID_REPORTS_TABLE_READY:
        return
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lexisearch.paid_reports (
            report_id TEXT PRIMARY KEY,
            search_id TEXT,
            order_id TEXT UNIQUE NOT NULL,
            payment_id TEXT NOT NULL,
            buyer_email_enc TEXT NOT NULL,
            buyer_email_idx TEXT NOT NULL,
            buyer_phone_enc TEXT,
            query_name TEXT NOT NULL,
            search_type TEXT NOT NULL DEFAULT 'party',
            cases_count INTEGER NOT NULL DEFAULT 0,
            risk_level TEXT NOT NULL DEFAULT 'LOW',
            counts_json JSONB,
            records_json JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        ALTER TABLE lexisearch.paid_reports ADD COLUMN IF NOT EXISTS search_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_paid_reports_email_idx
            ON lexisearch.paid_reports (buyer_email_idx, created_at DESC);
    """)
    _PAID_REPORTS_TABLE_READY = True


def _save_paid_report(
    order_id: str,
    payment_id: str,
    email: str,
    phone: str,
    query_name: str,
    search_type: str,
    risk_level: str,
    counts: dict,
    records: list,
    search_id: Optional[str] = None,
) -> dict:
    """Persists a verified paid Pay-Per-Search report to PostgreSQL (encrypted PII) + in-memory mirror."""
    from datetime import datetime as _dt
    now_dt = _dt.utcnow()
    report_id = f"RPT-{now_dt.strftime('%Y%m%d')}-{_secrets.token_hex(3).upper()}"
    resolved_search_id = (search_id or "").strip() or f"SRCH-{now_dt.strftime('%Y%m%d')}-{_secrets.token_hex(3).upper()}"
    created_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    cases_count = len(records or [])
    email_clean = (email or "").strip().lower()

    report_obj = {
        "report_id": report_id,
        "search_id": resolved_search_id,
        "order_id": order_id,
        "payment_id": payment_id,
        "email": email_clean,
        "phone": (phone or "").strip(),
        "query_name": query_name or "Subject",
        "search_type": search_type or "party",
        "cases_count": cases_count,
        "risk_level": (risk_level or "LOW").upper(),
        "counts": counts or {},
        "records": records or [],
        "created_at": created_iso,
    }
    with _PREVIEW_LOCK:
        _PAID_REPORTS_STORE[report_id] = report_obj

    try:
        from app.db.postgres import get_pg_conn
        from app.core.crypto import encrypt_pii, blind_index

        with get_pg_conn() as conn:
            if conn is not None:
                with conn.cursor() as cur:
                    _ensure_paid_reports_table(cur)
                    cur.execute(
                        """
                        INSERT INTO lexisearch.paid_reports (
                            report_id, search_id, order_id, payment_id,
                            buyer_email_enc, buyer_email_idx, buyer_phone_enc,
                            query_name, search_type, cases_count, risk_level,
                            counts_json, records_json
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                        ON CONFLICT (order_id) DO NOTHING
                        RETURNING report_id, created_at;
                        """,
                        (
                            report_id,
                            resolved_search_id,
                            order_id,
                            payment_id,
                            encrypt_pii(email_clean),
                            blind_index(email_clean),
                            encrypt_pii(phone) if phone else "",
                            report_obj["query_name"],
                            report_obj["search_type"],
                            cases_count,
                            report_obj["risk_level"],
                            json.dumps(counts or {}, default=str),
                            json.dumps(records or [], default=str),
                        ),
                    )
                    row = cur.fetchone()
                    if row:
                        report_obj["report_id"] = row[0]
                        if row[1]:
                            report_obj["created_at"] = row[1].isoformat()
    except Exception as e:
        print(f"[PaidReportsPG] Save warning: {e}")

    return report_obj


def _delete_paid_reports_for_email(email: str, report_ids: List[str]) -> int:
    """Deletes one or more paid reports belonging strictly to the given verified buyer email."""
    email_clean = (email or "").strip().lower()
    clean_ids = [str(rid).strip() for rid in (report_ids or []) if str(rid).strip()]
    if not email_clean or not clean_ids:
        return 0

    deleted_mem = 0
    with _PREVIEW_LOCK:
        for rid in clean_ids:
            rep = _PAID_REPORTS_STORE.get(rid)
            if rep and str(rep.get("email") or "").strip().lower() == email_clean:
                del _PAID_REPORTS_STORE[rid]
                deleted_mem += 1

    deleted_pg = 0
    try:
        from app.db.postgres import get_pg_conn
        from app.core.crypto import blind_index

        with get_pg_conn() as conn:
            if conn is not None:
                with conn.cursor() as cur:
                    _ensure_paid_reports_table(cur)
                    cur.execute(
                        """
                        DELETE FROM lexisearch.paid_reports
                        WHERE buyer_email_idx = %s AND report_id = ANY(%s);
                        """,
                        (blind_index(email_clean), clean_ids),
                    )
                    deleted_pg = cur.rowcount or 0
    except Exception as e:
        print(f"[PaidReports] PG delete warning: {e}")

    return max(deleted_mem, deleted_pg)


def _list_paid_reports_for_email(email: str, page: int = 1, page_size: int = 10) -> dict:
    email_clean = (email or "").strip().lower()
    page = max(1, int(page))
    page_size = max(1, min(50, int(page_size)))
    offset = (page - 1) * page_size

    try:
        from app.db.postgres import get_pg_conn
        from app.core.crypto import blind_index

        b_idx = blind_index(email_clean)
        with get_pg_conn() as conn:
            if conn is not None:
                with conn.cursor() as cur:
                    _ensure_paid_reports_table(cur)
                    cur.execute(
                        "SELECT COUNT(*) FROM lexisearch.paid_reports WHERE buyer_email_idx = %s;",
                        (b_idx,),
                    )
                    total = int(cur.fetchone()[0] or 0)
                    cur.execute(
                        """
                        SELECT report_id, search_id, query_name, search_type, cases_count, risk_level, payment_id, created_at
                        FROM lexisearch.paid_reports
                        WHERE buyer_email_idx = %s
                        ORDER BY created_at DESC
                        LIMIT %s OFFSET %s;
                        """,
                        (b_idx, page_size, offset),
                    )
                    rows = cur.fetchall()
                    reports = [
                        {
                            "report_id": r[0],
                            "search_id": r[1] or "—",
                            "query_name": r[2],
                            "search_type": r[3],
                            "cases_count": int(r[4] or 0),
                            "risk_level": r[5] or "LOW",
                            "payment_id": r[6],
                            "created_at": r[7].isoformat() if r[7] else "",
                        }
                        for r in rows
                    ]
                    return {"total": total, "page": page, "page_size": page_size, "reports": reports}
    except Exception as e:
        print(f"[PaidReportsPG] List warning (using memory fallback): {e}")

    # In-memory fallback
    with _PREVIEW_LOCK:
        matched = [r for r in _PAID_REPORTS_STORE.values() if r.get("email") == email_clean]
    matched.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    total = len(matched)
    sliced = matched[offset : offset + page_size]
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "reports": [
            {
                "report_id": r["report_id"],
                "search_id": r.get("search_id") or "—",
                "query_name": r["query_name"],
                "search_type": r["search_type"],
                "cases_count": r["cases_count"],
                "risk_level": r["risk_level"],
                "payment_id": r["payment_id"],
                "created_at": r["created_at"],
            }
            for r in sliced
        ],
    }


def _get_paid_report_for_email(report_id: str, email: str) -> Optional[dict]:
    email_clean = (email or "").strip().lower()
    clean_rid = (report_id or "").strip()
    if not clean_rid:
        return None

    try:
        from app.db.postgres import get_pg_conn
        from app.core.crypto import blind_index

        b_idx = blind_index(email_clean)
        with get_pg_conn() as conn:
            if conn is not None:
                with conn.cursor() as cur:
                    _ensure_paid_reports_table(cur)
                    cur.execute(
                        """
                        SELECT report_id, search_id, order_id, payment_id, query_name, search_type,
                               cases_count, risk_level, counts_json, records_json, created_at
                        FROM lexisearch.paid_reports
                        WHERE report_id = %s AND buyer_email_idx = %s;
                        """,
                        (clean_rid, b_idx),
                    )
                    r = cur.fetchone()
                    if r:
                        counts = r[8] if isinstance(r[8], dict) else (json.loads(r[8]) if r[8] else {})
                        records = r[9] if isinstance(r[9], list) else (json.loads(r[9]) if r[9] else [])
                        return {
                            "report_id": r[0],
                            "search_id": r[1] or "—",
                            "order_id": r[2],
                            "payment_id": r[3],
                            "query_name": r[4],
                            "search_type": r[5],
                            "cases_count": int(r[6] or 0),
                            "risk_level": r[7] or "LOW",
                            "counts": counts,
                            "records": records,
                            "created_at": r[10].isoformat() if r[10] else "",
                        }
    except Exception as e:
        print(f"[PaidReportsPG] Get warning (checking memory fallback): {e}")

    with _PREVIEW_LOCK:
        entry = _PAID_REPORTS_STORE.get(clean_rid)
        if entry and entry.get("email") == email_clean:
            return entry
    return None





def _persist_payment_order_pg(order_id: str, preview_token: str, email: str, phone: str, amount_paise: int, status: str, payment_id: Optional[str] = None):
    """SEC-011 & SEC-013: Persists payment orders to PostgreSQL with AES-256-GCM encrypted buyer PII."""
    global _PAYMENT_TABLE_READY
    try:
        from app.db.postgres import get_pg_conn
        from app.core.crypto import encrypt_pii, blind_index

        with get_pg_conn() as conn:
            if conn is None:
                return
            with conn.cursor() as cur:
                if not _PAYMENT_TABLE_READY:
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS lexisearch.payment_orders (
                            order_id TEXT PRIMARY KEY,
                            preview_token TEXT NOT NULL,
                            buyer_email_enc TEXT NOT NULL,
                            buyer_email_idx TEXT NOT NULL,
                            buyer_phone_enc TEXT,
                            amount_paise INTEGER NOT NULL,
                            status TEXT NOT NULL DEFAULT 'created',
                            payment_id TEXT,
                            created_at TIMESTAMPTZ DEFAULT NOW(),
                            updated_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        CREATE INDEX IF NOT EXISTS idx_payment_orders_email_idx ON lexisearch.payment_orders (buyer_email_idx);
                    """)
                    _PAYMENT_TABLE_READY = True
                cur.execute(
                    """
                    INSERT INTO lexisearch.payment_orders
                        (order_id, preview_token, buyer_email_enc, buyer_email_idx, buyer_phone_enc, amount_paise, status, payment_id, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (order_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        payment_id = COALESCE(EXCLUDED.payment_id, lexisearch.payment_orders.payment_id),
                        updated_at = NOW();
                    """,
                    (
                        order_id,
                        preview_token,
                        encrypt_pii(email),
                        blind_index(email),
                        encrypt_pii(phone) if phone else "",
                        amount_paise,
                        status,
                        payment_id,
                    ),
                )
    except Exception as e:
        print(f"[PaymentPG] Persist warning: {e}")





def _set_auth_cookie(response, token: str, request: Optional[Request] = None):
    """Sets JWT access_token in an HttpOnly, SameSite=Lax cookie (Secure in prod/HTTPS)."""
    from app.core.security import ACCESS_TOKEN_EXPIRE_MINUTES
    is_https = bool(request and (request.url.scheme == "https" or (request.headers.get("x-forwarded-proto") or "").lower() == "https"))
    response.set_cookie(
        key="access_token",
        value=token,
        max_age=int(ACCESS_TOKEN_EXPIRE_MINUTES) * 60,
        httponly=True,
        samesite="lax",
        secure=(is_https or _is_prod_env),
        path="/",
    )


