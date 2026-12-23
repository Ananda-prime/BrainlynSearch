import os
import sys
import io
import re
import json
import difflib
import psycopg2
import time
import sqlite3
import threading
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor

# Ensure current module directory is in sys.path for relative imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv
# Load environment variables explicitly from root .env before any service imports
env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env")
load_dotenv(dotenv_path=env_path, override=True)
load_dotenv(override=True)

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Depends, BackgroundTasks, Request
from fastapi.responses import FileResponse, StreamingResponse, HTMLResponse, Response, RedirectResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from elasticsearch import Elasticsearch
from fastapi.middleware.cors import CORSMiddleware
from psycopg2.extras import RealDictCursor
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles

try:
    from api.query_builder import build_es_query
    from api.cache import generate_cache_key, get_cached_result, set_cached_result
    from api.services.ecourts_service import sync_fetch_ecourts, LIVE_SYNC_ENABLED, fetch_case_report_by_cnr
    from api.services.similarity_engine import filter_and_score_ecourts_records
    from api.services.ingestion_worker import persist_ecourts_records, save_case_report, get_case_report_from_db
    from api.services.voter_matcher import (
        lookup_voter_by_epic,
        search_voter_profiles,
        build_synthetic_voter_profile,
        apply_voter_identity_scoring,
        get_voter_db_connection,
    )
    from api.api_key_auth import get_api_key_client, generate_api_key, list_api_keys, revoke_api_key
    from api.services.geoip_service import (
        extract_client_ip,
        resolve_ip_location,
        format_location_label,
        is_bot_user_agent,
        should_record_heartbeat,
        should_record_pageview,
        record_access_event_async,
    )
except ImportError:
    from query_builder import build_es_query
    from cache import generate_cache_key, get_cached_result, set_cached_result
    from services.ecourts_service import sync_fetch_ecourts, LIVE_SYNC_ENABLED, fetch_case_report_by_cnr
    from services.similarity_engine import filter_and_score_ecourts_records
    from services.ingestion_worker import persist_ecourts_records, save_case_report, get_case_report_from_db
    from services.voter_matcher import (
        lookup_voter_by_epic,
        search_voter_profiles,
        build_synthetic_voter_profile,
        apply_voter_identity_scoring,
        get_voter_db_connection,
    )
    from api_key_auth import get_api_key_client, generate_api_key, list_api_keys, revoke_api_key
    from services.geoip_service import (
        extract_client_ip,
        resolve_ip_location,
        format_location_label,
        is_bot_user_agent,
        should_record_heartbeat,
        should_record_pageview,
        record_access_event_async,
    )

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

_os_sync_stop_event = threading.Event()
_os_sync_thread: Optional[threading.Thread] = None
_myneta_sync_thread: Optional[threading.Thread] = None


def _opensanctions_daily_sync_loop():
    """
    Background daemon thread that keeps `lexisearch.opensanctions_records` updated
    once every OPENSANCTIONS_SYNC_INTERVAL_HOURS (default 24h) with unique records
    and automatic pruning of delisted/stale entries.
    """
    interval_hours = max(1.0, float(os.getenv("OPENSANCTIONS_SYNC_INTERVAL_HOURS", "24")))
    interval_seconds = interval_hours * 3600.0
    collections_raw = os.getenv("OPENSANCTIONS_SYNC_COLLECTIONS", "default")
    collections = [c.strip().lower() for c in collections_raw.split(",") if c.strip()] or ["default"]

    # Brief startup delay so FastAPI boots immediately without waiting on DB/network
    if _os_sync_stop_event.wait(timeout=15.0):
        return

    parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)

    try:
        from sync_opensanctions import (
            get_pg_connection,
            ensure_pg_table,
            get_last_sync_meta,
            run_opensanctions_sync,
        )
    except Exception as imp_err:
        print(f"[OpenSanctionsScheduler] Could not import sync_opensanctions: {imp_err}", flush=True)
        return

    while not _os_sync_stop_event.is_set():
        wait_seconds = interval_seconds
        try:
            conn = get_pg_connection()
            try:
                ensure_pg_table(conn)
                meta = get_last_sync_meta(conn)
                last_done = meta.get("last_sync_completed_at")
                if last_done is None:
                    with conn.cursor() as cur:
                        cur.execute("SELECT MAX(updated_at) FROM lexisearch.opensanctions_records")
                        last_done = cur.fetchone()[0]
            finally:
                conn.close()

            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            elapsed = (now_utc - last_done).total_seconds() if last_done else interval_seconds

            if elapsed < interval_seconds:
                wait_seconds = max(60.0, interval_seconds - elapsed)
                print(
                    f"[OpenSanctionsScheduler] Last sync was {elapsed / 3600:.1f}h ago. Next daily sync in {wait_seconds / 3600:.1f}h.",
                    flush=True,
                )
            else:
                print(
                    f"[OpenSanctionsScheduler] Starting scheduled daily OpenSanctions sync ({','.join(collections)})...",
                    flush=True,
                )
                result = run_opensanctions_sync(
                    collections=collections,
                    prune=True,
                    delta=True,
                    delta_hours=max(26, int(interval_hours) + 2),
                    use_advisory_lock=True,
                )
                print(f"[OpenSanctionsScheduler] Daily sync finished: {result}", flush=True)
                wait_seconds = interval_seconds
        except Exception as exc:
            print(f"[OpenSanctionsScheduler] Sync error (retrying in 1h): {exc}", flush=True)
            wait_seconds = 3600.0

        if _os_sync_stop_event.wait(timeout=wait_seconds):
            break


def _myneta_daily_sync_loop():
    """
    Background daemon thread that keeps `lexisearch.myneta_records` updated
    once every MYNETA_SYNC_INTERVAL_HOURS (default 24h) with unique candidates
    and winners from https://myneta.info/.
    """
    interval_hours = max(1.0, float(os.getenv("MYNETA_SYNC_INTERVAL_HOURS", "24")))
    interval_seconds = interval_hours * 3600.0
    elections_raw = os.getenv("MYNETA_ELECTIONS", "TamilNadu2026")
    elections = [e.strip() for e in elections_raw.split(",") if e.strip()] or ["TamilNadu2026"]

    if _os_sync_stop_event.wait(timeout=25.0):
        return

    parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)

    try:
        from sync_myneta import (
            get_pg_connection,
            ensure_pg_tables,
            get_last_sync_meta,
            run_myneta_sync,
        )
    except Exception as imp_err:
        print(f"[MyNetaScheduler] Could not import sync_myneta: {imp_err}", flush=True)
        return

    while not _os_sync_stop_event.is_set():
        wait_seconds = interval_seconds
        try:
            conn = get_pg_connection()
            due_elections: List[str] = []
            min_remaining = interval_seconds
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            try:
                ensure_pg_tables(conn)
                for slug in elections:
                    meta = get_last_sync_meta(conn, slug)
                    last_done = meta.get("last_sync_completed_at")
                    elapsed = (now_utc - last_done).total_seconds() if last_done else interval_seconds
                    if elapsed >= interval_seconds:
                        due_elections.append(slug)
                    else:
                        min_remaining = min(min_remaining, max(60.0, interval_seconds - elapsed))
            finally:
                conn.close()

            if not due_elections:
                wait_seconds = min_remaining
                print(
                    f"[MyNetaScheduler] All elections up to date. Next daily sync in {wait_seconds / 3600:.1f}h.",
                    flush=True,
                )
            else:
                print(
                    f"[MyNetaScheduler] Starting scheduled daily MyNeta sync ({','.join(due_elections)})...",
                    flush=True,
                )
                result = run_myneta_sync(
                    elections=due_elections,
                    winners_only=True,
                    prune=True,
                    use_lease_lock=True,
                )
                print(f"[MyNetaScheduler] Daily sync finished: {result}", flush=True)
                wait_seconds = interval_seconds
        except Exception as exc:
            print(f"[MyNetaScheduler] Sync error (retrying in 1h): {exc}", flush=True)
            wait_seconds = 3600.0

        if _os_sync_stop_event.wait(timeout=wait_seconds):
            break


def _clear_app_pycache() -> int:
    """Removes all __pycache__ directories inside the application directory on startup (skips .venv/.git)."""
    import shutil
    app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    removed = 0
    skip_dirs = {".venv", "venv", ".git", "node_modules"}
    for dirpath, dirnames, _ in os.walk(app_root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        if "__pycache__" in dirnames:
            target = os.path.join(dirpath, "__pycache__")
            shutil.rmtree(target, ignore_errors=True)
            removed += 1
            dirnames.remove("__pycache__")
    if removed:
        print(f"[Startup] Cleared {removed} __pycache__ director{'y' if removed == 1 else 'ies'} in {app_root}.", flush=True)
    return removed


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _os_sync_thread, _myneta_sync_thread
    _clear_app_pycache()
    _os_sync_stop_event.clear()
    if os.getenv("OPENSANCTIONS_DAILY_SYNC_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on"):
        _os_sync_thread = threading.Thread(
            target=_opensanctions_daily_sync_loop,
            name="opensanctions-daily-sync",
            daemon=True,
        )
        _os_sync_thread.start()
        print("[OpenSanctionsScheduler] Daily background sync enabled (24h interval).", flush=True)
    if os.getenv("MYNETA_DAILY_SYNC_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on"):
        _myneta_sync_thread = threading.Thread(
            target=_myneta_daily_sync_loop,
            name="myneta-daily-sync",
            daemon=True,
        )
        _myneta_sync_thread.start()
        print("[MyNetaScheduler] Daily background sync enabled (24h interval).", flush=True)
    try:
        yield
    finally:
        _os_sync_stop_event.set()


_is_prod_env = (os.getenv("NODE_ENV", "development") or "").strip().lower() in ("production", "prod")
app = FastAPI(
    title="Watch Dog AI Verification API",
    lifespan=lifespan,
    docs_url=None if _is_prod_env else "/docs",
    redoc_url=None if _is_prod_env else "/redoc",
    openapi_url=None if _is_prod_env else "/openapi.json",
)

# SEC-006: Production-safe 500 error sanitization (never leak raw Python/DB errors in prod)
from starlette.exceptions import HTTPException as _StarletteHTTPException
from fastapi.responses import JSONResponse as _JSONResponse

@app.exception_handler(_StarletteHTTPException)
async def _safe_http_exception_handler(request: Request, exc: _StarletteHTTPException):
    if exc.status_code >= 500 and _is_prod_env:
        print(f"[ProdError500] {request.method} {request.url.path}: {exc.detail}", flush=True)
        return _JSONResponse(status_code=exc.status_code, content={"detail": "Internal server error. Please try again later."})
    return _JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=getattr(exc, "headers", None))

@app.exception_handler(Exception)
async def _safe_unhandled_exception_handler(request: Request, exc: Exception):
    print(f"[UnhandledError] {request.method} {request.url.path}: {exc}", flush=True)
    msg = "Internal server error. Please try again later." if _is_prod_env else f"Internal error: {exc}"
    return _JSONResponse(status_code=500, content={"detail": msg})

# SEC-005: Restrict CORS origins via env (never wildcard in production)
_raw_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
_allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Razorpay-Signature"],
)

# Per-request client IP context variable so log_query() and nested helpers always know the caller IP
_CURRENT_REQUEST_IP: ContextVar[Optional[str]] = ContextVar("current_request_ip", default=None)

# Public & app HTML routes tracked for visitor/user page views
_TRACKED_PAGE_PATHS = {
    "/", "/app", "/login", "/login.html", "/index.html",
    "/dashboard", "/dashboard.html", "/user_dashboard", "/user_dashboard.html",
    "/privacy", "/privacy.html", "/terms", "/terms.html",
    "/litigation-search", "/company-verification", "/api-documentation", "/bulk-search",
    "/about-us", "/careers", "/blog", "/contact-support",
    "/dpdp-compliance", "/refund-policy",
}

# SEC-005: Security Headers Middleware + Visitor/User IP & Page-View Tracking
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    client_ip = extract_client_ip(request)
    ip_token = _CURRENT_REQUEST_IP.set(client_ip)
    path = request.url.path or "/"
    is_tracked_page = (request.method == "GET" and path in _TRACKED_PAGE_PATHS)
    existing_vid = request.cookies.get("wd_vid")
    visitor_id = existing_vid
    new_vid_generated = False

    if is_tracked_page and not visitor_id:
        visitor_id = uuid.uuid4().hex
        new_vid_generated = True

    try:
        response = await call_next(request)
    finally:
        _CURRENT_REQUEST_IP.reset(ip_token)

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://checkout.razorpay.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' data: https://fonts.gstatic.com; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com; "
        "frame-src 'self' https://api.razorpay.com https://checkout.razorpay.com; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none';"
    )
    if request.url.scheme == "https" or os.getenv("NODE_ENV", "development").strip().lower() in ("production", "prod"):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    if new_vid_generated and visitor_id:
        is_https = (request.url.scheme == "https")
        response.set_cookie(
            key="wd_vid",
            value=visitor_id,
            max_age=365 * 86400,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/",
        )

    # Record deduplicated page_view for tracked HTML pages (both anonymous & authenticated)
    if is_tracked_page and response.status_code < 400:
        ua = request.headers.get("user-agent") or ""
        if not is_bot_user_agent(ua):
            auth_email = None
            raw_tok = request.cookies.get("access_token")
            if raw_tok:
                try:
                    try:
                        from api.auth import decode_access_token
                    except ImportError:
                        from auth import decode_access_token
                    payload = decode_access_token(raw_tok)
                    if payload and payload.get("sub"):
                        auth_email = str(payload.get("sub")).strip().lower()
                except Exception:
                    auth_email = None

            dedup_key = auth_email or visitor_id or client_ip
            if should_record_pageview(dedup_key, path, window_seconds=300):
                record_access_event_async(
                    db_path=SQLITE_DB_PATH,
                    event_type="page_view",
                    ip_address=client_ip,
                    user_email=auth_email,
                    visitor_id=visitor_id,
                    is_authenticated=bool(auth_email),
                    user_agent=ua,
                    path=path,
                    referrer=request.headers.get("referer"),
                    redis_client=_get_redis(),
                    update_user_last_seen=bool(auth_email),
                )

    return response

# Project Root and Modular Frontend Directory
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FRONTEND_DIR = os.path.join(ROOT_DIR, "frontend")

# Mount ONLY Static Asset Directories (SEC-016: never expose raw /frontend or /static HTML bypassing auth injection)
if os.path.exists(os.path.join(FRONTEND_DIR, "css")):
    app.mount("/css", StaticFiles(directory=os.path.join(FRONTEND_DIR, "css")), name="css")
if os.path.exists(os.path.join(FRONTEND_DIR, "js")):
    app.mount("/js", StaticFiles(directory=os.path.join(FRONTEND_DIR, "js")), name="js")
if os.path.exists(os.path.join(FRONTEND_DIR, "assets")):
    app.mount("/assets", StaticFiles(directory=os.path.join(FRONTEND_DIR, "assets")), name="assets")


# Authentication Schemas
class UserSignup(BaseModel):
    name: str
    email: str
    password: str
    signup_type: str = "individual"  # "individual", "org_create", "org_join"
    org_name: Optional[str] = None

class VerifyOtpRequest(BaseModel):
    email: str
    otp: str

class ResendOtpRequest(BaseModel):
    email: str

class UpdateRoleRequest(BaseModel):
    role: str
    organization_name: Optional[str] = None
    organization_domain: Optional[str] = None
    tenant_id: Optional[str] = None
    subscription_status: Optional[str] = None

class UpdateStatusRequest(BaseModel):
    is_approved: bool

class UpdateSubscriptionRequest(BaseModel):
    subscription_status: str  # "purchased", "unpurchased", "subscribed", "unsubscribed"

class CreateUserRequest(BaseModel):
    email: str
    password: Optional[str] = None
    full_name: Optional[str] = None
    role: str = "individual"
    organization_name: Optional[str] = None
    organization_domain: Optional[str] = None
    tenant_id: Optional[str] = None
    subscription_status: Optional[str] = "unpurchased"

class CreateOrgRequest(BaseModel):
    organization_name: str
    organization_domain: Optional[str] = None
    admin_email: Optional[str] = None
    admin_name: Optional[str] = None
    admin_password: Optional[str] = None


# SQLite database path for local user storage
SQLITE_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.db")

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

    try:
        from api.query_builder import parse_date_range
    except ImportError:
        from query_builder import parse_date_range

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
            cur.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'individual';")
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
            cur.execute("UPDATE users SET plan_tier = 'professional' WHERE role = 'individual' AND LOWER(COALESCE(subscription_status, '')) IN ('purchased', 'subscribed');")
        if 'subscription_expires_at' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN subscription_expires_at TEXT;")
        if 'monthly_search_quota' not in columns:
            cur.execute("ALTER TABLE users ADD COLUMN monthly_search_quota INTEGER;")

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
        try:
            from api.cache import redis_client
        except ImportError:
            from cache import redis_client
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
    try:
        from api.auth import decode_access_token
    except ImportError:
        from auth import decode_access_token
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

def get_current_super_admin(email: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "individual"
        if role != "super_admin" and email.lower() not in ["anandavelan50@gmail.com", "admin@brainlyn.com"]:
            raise HTTPException(status_code=403, detail="Super Admin access required")
        return email
    finally:
        conn.close()

def get_current_admin_user(email: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "individual"
        if role not in ["super_admin", "org_admin"] and email.lower() not in ["anandavelan50@gmail.com", "admin@brainlyn.com"]:
            raise HTTPException(status_code=403, detail="Admin authorization required (Super Admin or Org Admin)")
        return email
    finally:
        conn.close()

# ──────────────────────────────────────────────────────────────────────────────
# Strict Server-Side Paywall & Anti-Leakage Enforcement (Zero-Data-Exposure)
# ──────────────────────────────────────────────────────────────────────────────
_PAID_ADMIN_EMAILS = {"anandavelan50@gmail.com", "admin@brainlyn.com", "balasubramaniam.mohan@gmail.com"}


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
            "role": row["role"] or "individual",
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
    role = (row["role"] or "individual").lower()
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
            return False
        role = (row["role"] or "individual").lower()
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


def _should_trigger_ecourts_live_sync(
    query_term: Optional[str],
    current_user: Optional[str],
    log_query_type: Optional[str],
    is_petitioner: bool = False,
    is_respondent: bool = False,
    registration_date: Optional[str] = None,
):
    """
    Decides whether to call live eCourts Partner API for this search:
      1. Paid-only gate (when ECOURTS_SYNC_PAID_USERS_ONLY=true): skips Landing Preview & Free Trial.
      2. Historical-year shortcut: skips live API for old historical year filters (< current_year - 1).
      3. Automatic Sync-TTL: skips live API if this normalized query was already synced within
         ECOURTS_QUERY_SYNC_TTL_DAYS (default 7 days); refreshes automatically once expired.
    Returns (should_sync: bool, reason: str, query_key: Optional[str]).
    """
    if not LIVE_SYNC_ENABLED or not query_term:
        return False, "disabled", None

    paid_only = (os.getenv("ECOURTS_SYNC_PAID_USERS_ONLY", "true") or "true").strip().lower() in ("1", "true", "yes")
    if paid_only:
        is_paid_unlock = (log_query_type == "paid_report_unlock")
        if not is_paid_unlock and (current_user == "public_preview@watchdog.ai" or not _is_paid_user(current_user)):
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

# Calculate the path to frontend files
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(BASE_DIR)
FRONTEND_DIR = os.path.join(ROOT_DIR, "frontend")

LANDING_PATH = os.path.join(FRONTEND_DIR, "watchdogAI_webapp.html")
INDEX_PATH = os.path.join(FRONTEND_DIR, "index.html")
DASHBOARD_PATH = os.path.join(FRONTEND_DIR, "dashboard.html")
USER_DASHBOARD_PATH = os.path.join(FRONTEND_DIR, "user_dashboard.html")
LOGIN_PATH = os.path.join(FRONTEND_DIR, "login.html")

INTERCEPTOR_SCRIPT = """
<script>
// Intercept fetch requests to add Authorization header
const originalFetch = window.fetch;
window.fetch = async function(...args) {
    let [resource, config] = args;
    if (!config) config = {};
    if (!config.headers) config.headers = {};
    
    const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
    if (token) {
        if (config.headers instanceof Headers) {
            config.headers.set("Authorization", `Bearer ${token}`);
        } else if (Array.isArray(config.headers)) {
            config.headers.push(["Authorization", `Bearer ${token}`]);
        } else {
            config.headers["Authorization"] = `Bearer ${token}`;
        }
    }
    
    const response = await originalFetch(resource, config);
    if (response.status === 401) {
        localStorage.removeItem("access_token");
        sessionStorage.removeItem("access_token");
        localStorage.removeItem("token");
        sessionStorage.removeItem("token");
        document.cookie = "access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
        window.location.replace("/?session=expired");
    }
    return response;
};
</script>
"""

@app.get("/")
def read_landing_page():
    """Serve the public Watch Dog AI landing webpage at root (/)."""
    if not os.path.exists(LANDING_PATH):
        raise HTTPException(status_code=404, detail="watchdogAI_webapp.html not found")
    return FileResponse(
        LANDING_PATH,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )

def _clean_redirect(request: Request, target_path: str) -> RedirectResponse:
    """Redirect legacy *.html URLs to clean canonical routes while preserving query params."""
    qs = request.url.query
    dest = f"{target_path}?{qs}" if qs else target_path
    return RedirectResponse(url=dest, status_code=301)

@app.get("/index.html", include_in_schema=False)
def redirect_index_html(request: Request):
    return _clean_redirect(request, "/app")

@app.get("/app")
def read_index_page():
    # Read index.html dynamically to inject authentication & interceptor scripts
    if not os.path.exists(INDEX_PATH):
        raise HTTPException(status_code=404, detail="index.html not found")
        
    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()
        
    check_auth_script = """
    <script>
    // Route protection: check for access token, validate JWT, and redirect if missing/expired
    function checkAuth() {
        const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
        if (!token) {
            window.location.replace("/login");
            return;
        }
        try {
            const parts = token.split('.');
            if (parts.length !== 3) {
                throw new Error("Invalid token format");
            }
            const payload = JSON.parse(atob(parts[1].replace(/-/g, '+').replace(/_/g, '/')));
            const currentTime = Math.floor(Date.now() / 1000);
            if (payload.exp && currentTime >= payload.exp) {
                throw new Error("Token expired");
            }
            document.cookie = "access_token=" + encodeURIComponent(token) + "; path=/; max-age=86400; SameSite=Lax";
        } catch (e) {
            localStorage.removeItem("access_token");
            sessionStorage.removeItem("access_token");
            localStorage.removeItem("token");
            sessionStorage.removeItem("token");
            window.location.replace("/login");
        }
    }
    checkAuth();
    
    // Listen for pageshow event (handles back button / bfcache restores)
    window.addEventListener("pageshow", function(event) {
        checkAuth();
    });
    </script>
    """
    
    # Inject checkAuth at the top of <head> to run synchronously before any DOM parsing/painting
    html_content = html_content.replace("<head>", f"<head>{check_auth_script}")
    # Inject fetch interceptor and UI buttons at the end of body
    html_content = html_content.replace("</body>", f"{INTERCEPTOR_SCRIPT}</body>")
    
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return HTMLResponse(content=html_content, status_code=200, headers=headers)

@app.get("/dashboard.html", include_in_schema=False)
def redirect_dashboard_html(request: Request):
    return _clean_redirect(request, "/report")

@app.get("/report")
def read_dashboard():
    # Read dashboard.html dynamically to inject authentication & interceptor scripts
    if not os.path.exists(DASHBOARD_PATH):
        raise HTTPException(status_code=404, detail="dashboard.html not found")
        
    with open(DASHBOARD_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()
        
    check_auth_script = """
    <script>
    // Route protection: check for access token, validate JWT, and redirect if missing/expired
    function checkAuth() {
        const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
        if (!token) {
            window.location.replace("/login");
            return;
        }
        try {
            const parts = token.split('.');
            if (parts.length !== 3) {
                throw new Error("Invalid token format");
            }
            const payload = JSON.parse(atob(parts[1].replace(/-/g, '+').replace(/_/g, '/')));
            const currentTime = Math.floor(Date.now() / 1000);
            if (payload.exp && currentTime >= payload.exp) {
                throw new Error("Token expired");
            }
            document.cookie = "access_token=" + encodeURIComponent(token) + "; path=/; max-age=86400; SameSite=Lax";
        } catch (e) {
            localStorage.removeItem("access_token");
            sessionStorage.removeItem("access_token");
            localStorage.removeItem("token");
            sessionStorage.removeItem("token");
            window.location.replace("/login");
        }
    }
    checkAuth();
    
    // Listen for pageshow event (handles back button / bfcache restores)
    window.addEventListener("pageshow", function(event) {
        checkAuth();
    });
    </script>
    """
    # Inject checkAuth at the top of <head> to run synchronously before any DOM parsing/painting
    html_content = html_content.replace("<head>", f"<head>{check_auth_script}")
    # Inject fetch interceptor and UI buttons at the end of body
    html_content = html_content.replace("</body>", f"{INTERCEPTOR_SCRIPT}</body>")
    
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return HTMLResponse(content=html_content, status_code=200, headers=headers)

@app.get("/user_dashboard.html", include_in_schema=False)
def redirect_user_dashboard_html(request: Request):
    return _clean_redirect(request, "/dashboard")

@app.get("/dashboard")
def read_user_dashboard():
    # Read user_dashboard.html dynamically to inject authentication & interceptor scripts
    if not os.path.exists(USER_DASHBOARD_PATH):
        raise HTTPException(status_code=404, detail="user_dashboard.html not found")
        
    with open(USER_DASHBOARD_PATH, "r", encoding="utf-8") as f:
        html_content = f.read()
        
    check_auth_script = """
    <script>
    // Route protection: check for access token, validate JWT, and redirect if missing/expired
    function checkAuth() {
        const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
        if (!token) {
            window.location.replace("/login");
            return;
        }
        try {
            const parts = token.split('.');
            if (parts.length !== 3) {
                throw new Error("Invalid token format");
            }
            const payload = JSON.parse(atob(parts[1].replace(/-/g, '+').replace(/_/g, '/')));
            const currentTime = Math.floor(Date.now() / 1000);
            if (payload.exp && currentTime >= payload.exp) {
                throw new Error("Token expired");
            }
            document.cookie = "access_token=" + encodeURIComponent(token) + "; path=/; max-age=86400; SameSite=Lax";
        } catch (e) {
            localStorage.removeItem("access_token");
            sessionStorage.removeItem("access_token");
            localStorage.removeItem("token");
            sessionStorage.removeItem("token");
            window.location.replace("/login");
        }
    }
    checkAuth();
    
    // Listen for pageshow event (handles back button / bfcache restores)
    window.addEventListener("pageshow", function(event) {
        checkAuth();
    });
    </script>
    """
    
    # Inject checkAuth at the top of <head> to run synchronously before any DOM parsing/painting
    html_content = html_content.replace("<head>", f"<head>{check_auth_script}")
    # Inject fetch interceptor and UI buttons at the end of body
    html_content = html_content.replace("</body>", f"{INTERCEPTOR_SCRIPT}</body>")
    
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return HTMLResponse(content=html_content, status_code=200, headers=headers)

@app.get("/login")
def read_login_page():
    if not os.path.exists(LOGIN_PATH):
        raise HTTPException(status_code=404, detail="login.html not found")
    return FileResponse(
        LOGIN_PATH,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )

@app.get("/login.html", include_in_schema=False)
def redirect_login_html(request: Request):
    return _clean_redirect(request, "/login")

TERMS_PATH = os.path.join(FRONTEND_DIR, "terms.html")
PRIVACY_PATH = os.path.join(FRONTEND_DIR, "privacy.html")

@app.get("/terms.html", include_in_schema=False)
def redirect_terms_html(request: Request):
    return _clean_redirect(request, "/terms")

@app.get("/terms")
def read_terms_page():
    return _render_legal_html_in_landing_theme(
        TERMS_PATH,
        title="Terms of Service",
        category="Legal",
        subtitle="Watch Dog AI Terms of Use, Conditions of Sale, and Platform Usage Agreement.",
        updated="September 22, 2026",
    )

@app.get("/privacy.html", include_in_schema=False)
def redirect_privacy_html(request: Request):
    return _clean_redirect(request, "/privacy")

@app.get("/privacy")
def read_privacy_page():
    return _render_legal_html_in_landing_theme(
        PRIVACY_PATH,
        title="Privacy Policy & Disclaimer",
        category="Legal",
        subtitle="How Watch Dog AI collects, protects, encrypts, and governs your personal and verification data.",
        updated="September 22, 2026",
    )


def _render_legal_html_in_landing_theme(html_path: str, title: str, category: str, subtitle: str, updated: str) -> HTMLResponse:
    """Wraps existing Watch Dog AI Privacy / Terms HTML content in the unified Landing Page theme + full footer."""
    if not os.path.exists(html_path):
        raise HTTPException(status_code=404, detail=f"{os.path.basename(html_path)} not found")
    with open(html_path, "r", encoding="utf-8") as f:
        raw = f.read()

    toc_m = re.search(r"<ol>(.*?)</ol>", raw, flags=re.S | re.I)
    toc_items = ""
    if toc_m:
        links = re.findall(r"<a\s+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", toc_m.group(1), flags=re.S | re.I)
        toc_items = "\n".join(
            f"<li><a href='{href}'><span class='toc-num'>{idx:02d}</span><span>{label.strip()}</span></a></li>"
            for idx, (href, label) in enumerate(links, start=1)
        )

    art_m = re.search(r"<article[^>]*class=[\"'][^\"']*tos-content[^\"']*[\"'][^>]*>(.*?)</article>", raw, flags=re.S | re.I)
    body_inner = art_m.group(1) if art_m else raw
    # Strip the old .tos-hero header since our landing hero banner replaces it
    body_inner = re.sub(r"<div\s+class=[\"']tos-hero[\"']>.*?</div>\s*", "", body_inner, count=1, flags=re.S | re.I)
    # Remove any old bottom footer links inside article
    body_inner = re.sub(r"<div\s+class=[\"']tos-footer[\"']>.*?</div>", "", body_inner, flags=re.S | re.I)

    wrapped_body = f"<div class='doc-card legal-prose'>{body_inner}</div>"
    return _build_landing_doc_html(title=title, category=category, subtitle=subtitle, updated=updated, toc_html=toc_items, sections_html=wrapped_body)


CONTENT_DOCS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "content_docs")
_ALLOWED_CONTENT_SLUGS = {
    "litigation-search",
    "company-verification",
    "api-documentation",
    "bulk-search",
    "about-us",
    "careers",
    "blog",
    "contact-support",
    "dpdp-compliance",
    "refund-policy",
}


def _render_content_doc_page(slug: str) -> HTMLResponse:
    import html as _html
    if slug not in _ALLOWED_CONTENT_SLUGS:
        raise HTTPException(status_code=404, detail="Document not found")
    txt_path = os.path.join(CONTENT_DOCS_DIR, f"{slug}.txt")
    if not os.path.exists(txt_path):
        raise HTTPException(status_code=404, detail=f"{slug}.txt not found")

    with open(txt_path, "r", encoding="utf-8") as f:
        raw_lines = f.read().splitlines()

    meta = {"TITLE": slug.replace("-", " ").title(), "CATEGORY": "Watch Dog AI", "SUBTITLE": "", "UPDATED": "December 2026"}
    body_start = 0
    for i, ln in enumerate(raw_lines):
        stripped = ln.strip()
        if not stripped:
            body_start = i + 1
            break
        if ":" in stripped and stripped.split(":", 1)[0].strip().upper() in meta:
            k, v = stripped.split(":", 1)
            meta[k.strip().upper()] = v.strip()
            body_start = i + 1
        else:
            body_start = i
            break

    def _format_inline(text: str) -> str:
        safe = _html.escape(text)
        safe = re.sub(r"`([^`]+)`", r"<code>\1</code>", safe)
        safe = re.sub(
            r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
            r"<a href='mailto:\1' style='color:#1d4ed8;font-weight:600;text-decoration:none;'>\1</a>",
            safe,
        )
        return safe

    sections = []
    current_sec = None
    in_list = False

    def _flush_list(sec):
        nonlocal in_list
        if in_list and sec is not None:
            sec["html"].append("</ul>")
            in_list = False

    for ln in raw_lines[body_start:]:
        s = ln.strip()
        if not s:
            _flush_list(current_sec)
            continue
        if s.startswith("## "):
            _flush_list(current_sec)
            heading = s[3:].strip()
            sec_id = f"sec-{len(sections) + 1}"
            current_sec = {"id": sec_id, "title": heading, "html": []}
            sections.append(current_sec)
        elif s.startswith("- "):
            if current_sec is None:
                current_sec = {"id": "sec-1", "title": "Overview", "html": []}
                sections.append(current_sec)
            if not in_list:
                current_sec["html"].append("<ul class='doc-list'>")
                in_list = True
            current_sec["html"].append(f"<li>{_format_inline(s[2:].strip())}</li>")
        else:
            if current_sec is None:
                current_sec = {"id": "sec-1", "title": "Overview", "html": []}
                sections.append(current_sec)
            _flush_list(current_sec)
            current_sec["html"].append(f"<p>{_format_inline(s)}</p>")
    _flush_list(current_sec)

    toc_html = "\n".join(
        f"<li><a href='#{sec['id']}'><span class='toc-num'>{idx:02d}</span><span>{_html.escape(sec['title'])}</span></a></li>"
        for idx, sec in enumerate(sections, start=1)
    )
    sections_html = "\n".join(
        f"""<section id='{sec['id']}' class='doc-card'>
            <div class='doc-card-head'>
                <span class='doc-sec-num'>{idx:02d}</span>
                <h2>{_html.escape(sec['title'])}</h2>
            </div>
            <div class='doc-card-body'>{''.join(sec['html'])}</div>
        </section>"""
        for idx, sec in enumerate(sections, start=1)
    )

    return _build_landing_doc_html(
        title=meta["TITLE"],
        category=meta["CATEGORY"],
        subtitle=meta["SUBTITLE"],
        updated=meta["UPDATED"],
        toc_html=toc_html,
        sections_html=sections_html,
    )


def _build_landing_doc_html(title: str, category: str, subtitle: str, updated: str, toc_html: str, sections_html: str) -> HTMLResponse:
    import html as _html
    title_esc = _html.escape(title)
    cat_esc = _html.escape(category)
    sub_esc = _html.escape(subtitle)
    upd_esc = _html.escape(updated)

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Watch Dog AI | {title_esc}</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Plus+Jakarta+Sans:wght@600;700;800&display=swap" rel="stylesheet">
    <style>
        * {{ box-sizing: border-box; scroll-behavior: smooth; }}
        body {{ margin: 0; font-family: 'Inter', sans-serif; background: #f8fafc; color: #0f172a; line-height: 1.7; }}
        .font-display {{ font-family: 'Plus Jakarta Sans', sans-serif; }}

        /* Landing Page Navbar */
        .wd-nav {{
            position: sticky; top: 0; z-index: 100;
            background: rgba(255, 255, 255, 0.96); backdrop-filter: blur(12px);
            border-bottom: 1px solid #e2e8f0; box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
        }}
        .wd-nav-inner {{
            max-width: 1200px; margin: 0 auto; padding: 0 24px; height: 68px;
            display: flex; align-items: center; justify-content: space-between; gap: 16px;
        }}
        .wd-brand {{ display: flex; align-items: center; gap: 12px; text-decoration: none; }}
        .wd-brand img {{ width: 40px; height: 44px; object-fit: contain; }}
        .wd-brand-name {{ font-family: 'Plus Jakarta Sans', sans-serif; font-weight: 800; font-size: 20px; color: #0f172a; letter-spacing: -0.02em; line-height: 1.05; }}
        .wd-brand-name span {{ color: #2563eb; }}
        .wd-brand-sub {{ font-size: 10px; font-weight: 700; letter-spacing: 0.14em; color: #64748b; text-transform: uppercase; display: block; margin-top: 2px; }}
        .wd-nav-links {{ display: flex; align-items: center; gap: 26px; }}
        .wd-nav-links a {{ text-decoration: none; color: #334155; font-size: 14px; font-weight: 500; transition: color 0.15s; }}
        .wd-nav-links a:hover {{ color: #1d4ed8; }}
        .wd-nav-cta {{ display: flex; align-items: center; gap: 10px; }}
        .btn-outline {{ padding: 8px 16px; border-radius: 10px; font-size: 13px; font-weight: 600; color: #1d4ed8; border: 1px solid #bfdbfe; background: #ffffff; text-decoration: none; transition: all 0.2s; }}
        .btn-outline:hover {{ background: #eff6ff; border-color: #93c5fd; }}
        .btn-primary {{ padding: 9px 18px; border-radius: 10px; font-size: 13px; font-weight: 600; color: #ffffff; background: #1d4ed8; border: 1px solid #1d4ed8; text-decoration: none; box-shadow: 0 4px 12px rgba(29, 78, 216, 0.25); transition: all 0.2s; }}
        .btn-primary:hover {{ background: #1e40af; }}
        @media (max-width: 820px) {{ .wd-nav-links {{ display: none; }} }}

        /* Royal Blue Landing Hero Banner */
        .wd-hero {{
            background: linear-gradient(135deg, #1e3a8a 0%, #1e40af 45%, #2563eb 100%);
            color: #ffffff; padding: 54px 24px 64px; position: relative; overflow: hidden;
        }}
        .wd-hero::after {{
            content: ''; position: absolute; right: -80px; top: -80px; width: 340px; height: 340px;
            background: radial-gradient(circle, rgba(245,158,11,0.22) 0%, rgba(37,99,235,0) 70%);
            pointer-events: none;
        }}
        .wd-hero-inner {{ max-width: 1120px; margin: 0 auto; position: relative; z-index: 2; }}
        .wd-cat-pill {{
            display: inline-flex; align-items: center; gap: 6px; padding: 5px 14px; border-radius: 999px;
            background: rgba(245, 158, 11, 0.18); border: 1px solid rgba(251, 191, 36, 0.45);
            color: #fde68a; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em;
            margin-bottom: 16px;
        }}
        .wd-hero h1 {{
            font-family: 'Plus Jakarta Sans', sans-serif; font-size: clamp(2rem, 3.6vw, 2.75rem);
            font-weight: 800; margin: 0 0 12px; letter-spacing: -0.02em; line-height: 1.15;
        }}
        .wd-hero-sub {{ max-width: 720px; font-size: 1.05rem; color: #dbeafe; margin: 0 0 22px; line-height: 1.6; }}
        .wd-hero-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 14px 22px; font-size: 12.5px; color: #bfdbfe; }}
        .wd-hero-meta span {{ display: inline-flex; align-items: center; gap: 6px; }}
        .wd-dot {{ width: 7px; height: 7px; border-radius: 999px; background: #34d399; display: inline-block; }}

        /* Main 2-Column Layout */
        .wd-container {{ max-width: 1120px; margin: -28px auto 56px; padding: 0 24px; position: relative; z-index: 5; display: grid; grid-template-columns: 270px 1fr; gap: 26px; align-items: start; }}
        @media (max-width: 860px) {{ .wd-container {{ grid-template-columns: 1fr; margin-top: 24px; }} .wd-sidebar {{ position: static !important; }} }}

        /* Sticky Left Sidebar */
        .wd-sidebar {{ position: sticky; top: 88px; display: flex; flex-direction: column; gap: 16px; }}
        .wd-toc-card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 18px; padding: 20px; box-shadow: 0 10px 28px rgba(15, 23, 42, 0.06); max-height: 55vh; overflow-y: auto; }}
        .wd-toc-title {{ font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em; color: #64748b; margin-bottom: 14px; }}
        .wd-toc-card ul {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 6px; }}
        .wd-toc-card a {{
            display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 10px;
            text-decoration: none; color: #334155; font-size: 13px; font-weight: 500; transition: all 0.15s;
        }}
        .wd-toc-card a:hover {{ background: #eff6ff; color: #1d4ed8; }}
        .toc-num {{
            font-size: 11px; font-weight: 700; color: #2563eb; background: #dbeafe;
            width: 24px; height: 24px; border-radius: 7px; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
        }}
        .wd-help-card {{
            background: linear-gradient(135deg, #1e3a8a 0%, #1d4ed8 100%); color: #ffffff;
            border-radius: 18px; padding: 20px; box-shadow: 0 10px 24px rgba(30, 58, 138, 0.2);
        }}
        .wd-help-card h4 {{ margin: 0 0 6px; font-family: 'Plus Jakarta Sans', sans-serif; font-size: 15px; font-weight: 700; }}
        .wd-help-card p {{ margin: 0 0 14px; font-size: 12.5px; color: #dbeafe; line-height: 1.5; }}
        .wd-help-btn {{
            display: block; text-align: center; padding: 9px 14px; border-radius: 10px;
            background: #f59e0b; color: #ffffff; font-size: 13px; font-weight: 700; text-decoration: none; transition: background 0.2s;
        }}
        .wd-help-btn:hover {{ background: #d97706; }}

        /* Content Section Cards */
        .wd-content {{ display: flex; flex-direction: column; gap: 18px; }}
        .doc-card {{
            background: #ffffff; border: 1px solid #e2e8f0; border-radius: 18px;
            padding: 28px 30px; box-shadow: 0 8px 24px rgba(15, 23, 42, 0.05);
            scroll-margin-top: 90px; transition: border-color 0.2s, box-shadow 0.2s;
        }}
        .doc-card:hover {{ border-color: #bfdbfe; box-shadow: 0 12px 28px rgba(30, 64, 175, 0.08); }}
        .doc-card-head {{ display: flex; align-items: center; gap: 12px; margin-bottom: 14px; padding-bottom: 12px; border-bottom: 1px solid #f1f5f9; }}
        .doc-sec-num {{
            width: 32px; height: 32px; border-radius: 10px; background: #eff6ff; color: #1d4ed8;
            font-family: 'Plus Jakarta Sans', sans-serif; font-weight: 800; font-size: 13px;
            display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
        }}
        .doc-card h2 {{ margin: 0; font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1.2rem; font-weight: 700; color: #0f172a; }}
        .doc-card-body p {{ margin: 0 0 12px; color: #475569; font-size: 0.95rem; }}
        .doc-card-body p:last-child {{ margin-bottom: 0; }}
        .doc-list {{ list-style: none; padding: 0; margin: 6px 0 0; display: flex; flex-direction: column; gap: 10px; }}
        .doc-list li {{ position: relative; padding-left: 28px; color: #334155; font-size: 0.94rem; }}
        .doc-list li::before {{
            content: '✓'; position: absolute; left: 0; top: 2px;
            width: 18px; height: 18px; border-radius: 999px; background: #dcfce7; color: #15803d;
            font-size: 11px; font-weight: 800; display: inline-flex; align-items: center; justify-content: center;
        }}
        /* Legal Prose (Privacy / Terms inside landing theme) */
        .legal-prose section {{ scroll-margin-top: 90px; margin-top: 26px; padding-top: 22px; border-top: 1px solid #f1f5f9; }}
        .legal-prose h2 {{ font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1.18rem; font-weight: 700; color: #1e3a8a; margin: 0 0 10px; }}
        .legal-prose h3 {{ font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1rem; font-weight: 700; color: #0f172a; margin: 16px 0 8px; }}
        .legal-prose p {{ color: #475569; font-size: 0.94rem; margin: 0 0 12px; }}
        .legal-prose ul, .legal-prose ol {{ color: #334155; font-size: 0.93rem; padding-left: 22px; margin: 0 0 14px; display: flex; flex-direction: column; gap: 6px; }}
        .legal-prose .tos-notice {{ background: #fffbeb; border: 1px solid #fcd34d; border-left: 4px solid #f59e0b; border-radius: 12px; padding: 14px 18px; font-size: 0.86rem; font-weight: 600; color: #78350f; margin: 14px 0; }}
        .legal-prose a {{ color: #1d4ed8; font-weight: 600; text-decoration: none; }}
        .legal-prose a:hover {{ text-decoration: underline; }}
        code {{ background: #eff6ff; color: #1e40af; padding: 2px 7px; border-radius: 6px; font-size: 0.86em; font-weight: 600; }}

        /* Bottom CTA Banner */
        .wd-cta-banner {{
            margin-top: 8px; background: linear-gradient(135deg, #1e3a8a 0%, #2563eb 100%);
            border-radius: 20px; padding: 28px 32px; color: #ffffff;
            display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 18px;
            box-shadow: 0 16px 32px rgba(30, 58, 138, 0.22);
        }}
        .wd-cta-banner h3 {{ margin: 0 0 4px; font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1.25rem; font-weight: 800; }}
        .wd-cta-banner p {{ margin: 0; font-size: 0.9rem; color: #dbeafe; }}
        .wd-cta-actions {{ display: flex; flex-wrap: wrap; gap: 10px; }}
        .btn-amber {{ padding: 11px 22px; border-radius: 12px; background: #f59e0b; color: #ffffff; font-weight: 700; font-size: 14px; text-decoration: none; box-shadow: 0 8px 18px rgba(245, 158, 11, 0.35); transition: background 0.2s; }}
        .btn-amber:hover {{ background: #d97706; }}
        .btn-glass {{ padding: 11px 20px; border-radius: 12px; background: rgba(255,255,255,0.14); border: 1px solid rgba(255,255,255,0.28); color: #ffffff; font-weight: 600; font-size: 14px; text-decoration: none; transition: background 0.2s; }}
        .btn-glass:hover {{ background: rgba(255,255,255,0.22); }}

        /* Full 4-Column Landing Page Footer (All 12 Links) */
        .wd-footer {{ background: #111827; color: #9ca3af; padding: 48px 24px 32px; margin-top: 48px; }}
        .wd-footer-grid {{ max-width: 1120px; margin: 0 auto 32px; display: grid; grid-template-columns: 1.4fr 1fr 1fr 1fr; gap: 32px; }}
        @media (max-width: 780px) {{ .wd-footer-grid {{ grid-template-columns: 1fr 1fr; }} }}
        @media (max-width: 480px) {{ .wd-footer-grid {{ grid-template-columns: 1fr; }} }}
        .wd-footer-brand {{ display: flex; align-items: center; gap: 10px; color: #ffffff; font-family: 'Plus Jakarta Sans', sans-serif; font-weight: 800; font-size: 18px; margin-bottom: 12px; }}
        .wd-footer-brand img {{ width: 34px; height: 34px; object-fit: contain; }}
        .wd-footer-col h4 {{ color: #d1d5db; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; margin: 0 0 14px; }}
        .wd-footer-col ul {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 9px; font-size: 13.5px; }}
        .wd-footer-col a {{ color: #9ca3af; text-decoration: none; transition: color 0.15s; }}
        .wd-footer-col a:hover {{ color: #ffffff; }}
        .wd-compliance-row {{ max-width: 1120px; margin: 0 auto; display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 12px; padding: 20px 0 24px; border-top: 1px solid rgba(255,255,255,0.08); }}
        .wd-cert-badge {{ display: inline-flex; align-items: center; gap: 10px; padding: 8px 14px; border-radius: 12px; background: rgba(255,255,255,0.04); border: 1px solid rgba(148,163,184,0.2); transition: all 0.2s ease; }}
        .wd-cert-badge:hover {{ background: rgba(255,255,255,0.08); border-color: rgba(147,197,253,0.45); transform: translateY(-1px); }}
        .wd-cert-title {{ font-size: 12px; font-weight: 700; color: #f1f5f9; letter-spacing: 0.02em; line-height: 1.15; }}
        .wd-cert-sub {{ font-size: 10px; font-weight: 500; color: #94a3b8; letter-spacing: 0.03em; line-height: 1.2; margin-top: 2px; }}
        .wd-footer-bottom {{ max-width: 1120px; margin: 0 auto; padding-top: 22px; border-top: 1px solid #1f2937; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; font-size: 12.5px; color: #6b7280; }}
    </style>
</head>
<body>
    <nav class="wd-nav">
        <div class="wd-nav-inner">
            <a href="/" class="wd-brand">
                <img src="/assets/watchdog-icon-sm.png" alt="Watch Dog AI">
                <div>
                    <div class="wd-brand-name">WATCH DOG <span>AI</span></div>
                    <span class="wd-brand-sub">Person Check &amp; Verification</span>
                </div>
            </a>
            <div class="wd-nav-links">
                <a href="/">Home</a>
                <a href="/#search">Search</a>
                <a href="/#pricing">Pricing</a>
                <a href="/#reports">My Reports</a>
                <a href="/about-us">About</a>
            </div>
            <div class="wd-nav-cta">
                <a href="/" class="btn-outline">← Home</a>
                <a href="/#search" class="btn-primary">Start Search</a>
            </div>
        </div>
    </nav>

    <header class="wd-hero">
        <div class="wd-hero-inner">
            <div class="wd-cat-pill">★ {cat_esc}</div>
            <h1>{title_esc}</h1>
            <p class="wd-hero-sub">{sub_esc}</p>
            <div class="wd-hero-meta">
                <span><i class="wd-dot"></i> Last Updated: {upd_esc}</span>
                <span><i class="wd-dot"></i> ISO 27001 &amp; SOC 2 Type II</span>
                <span><i class="wd-dot"></i> DPDP Act 2023 &amp; RBI Compliant</span>
            </div>
        </div>
    </header>

    <div class="wd-container">
        <aside class="wd-sidebar">
            <div class="wd-toc-card">
                <div class="wd-toc-title">On This Page</div>
                <ul>{toc_html}</ul>
            </div>
            <div class="wd-help-card">
                <h4>Need Enterprise Access?</h4>
                <p>Get bulk Excel screening, REST API keys, and dedicated compliance support for your organization.</p>
                <a href="/contact-support" class="wd-help-btn">Contact Support</a>
            </div>
        </aside>

        <main class="wd-content">
            {sections_html}

            <div class="wd-cta-banner">
                <div>
                    <h3>Ready to run a verified check?</h3>
                    <p>Screen Indian Courts, MCA Corporate Registries &amp; Global AML/PEP lists in seconds.</p>
                </div>
                <div class="wd-cta-actions">
                    <a href="/#search" class="btn-amber">Start Search — ₹299</a>
                    <a href="/#pricing" class="btn-glass">View Pricing</a>
                </div>
            </div>
        </main>
    </div>

    <footer class="wd-footer">
        <div class="wd-footer-grid">
            <div>
                <div class="wd-footer-brand">
                    <img src="/assets/watchdog-icon-dark.png" alt="Watch Dog AI">
                    <span>WATCH DOG <span style="color:#60a5fa;">AI</span></span>
                </div>
                <p style="font-size:13.5px;line-height:1.6;margin:0 0 8px;">India's most trusted legal verification platform. Powered by real-time court data APIs.</p>
                <div style="font-size:12px;color:#6b7280;">watchdogai.in</div>
            </div>
            <div class="wd-footer-col">
                <h4>Product</h4>
                <ul>
                    <li><a href="/litigation-search">Litigation Search</a></li>
                    <li><a href="/company-verification">Company Verification</a></li>
                    <li><a href="/api-documentation">API Documentation</a></li>
                    <li><a href="/bulk-search">Bulk Search</a></li>
                </ul>
            </div>
            <div class="wd-footer-col">
                <h4>Company</h4>
                <ul>
                    <li><a href="/about-us">About Us</a></li>
                    <li><a href="/careers">Careers</a></li>
                    <li><a href="/blog">Blog</a></li>
                    <li><a href="/contact-support">Contact Support</a></li>
                </ul>
            </div>
            <div class="wd-footer-col">
                <h4>Legal</h4>
                <ul>
                    <li><a href="/privacy">Privacy Policy</a></li>
                    <li><a href="/terms">Terms of Service</a></li>
                    <li><a href="/dpdp-compliance">DPDP Compliance</a></li>
                    <li><a href="/refund-policy">Refund Policy</a></li>
                </ul>
            </div>
        </div>
        <div class="wd-compliance-row" aria-label="Security and Compliance Certifications">
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" stroke="#60a5fa" stroke-width="1.6" fill="rgba(30,58,138,0.45)"/><rect x="6" y="13.5" width="28" height="13" rx="3" fill="#0f172a" stroke="#60a5fa" stroke-width="1"/><text x="20" y="22.8" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="8.2" font-weight="800">ISO</text></svg><div><div class="wd-cert-title">ISO 27001</div><div class="wd-cert-sub">InfoSec Certified</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" stroke="#38bdf8" stroke-width="1.6" fill="rgba(12,74,110,0.45)"/><rect x="6" y="13.5" width="28" height="13" rx="3" fill="#0f172a" stroke="#38bdf8" stroke-width="1"/><text x="20" y="22.8" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="8.2" font-weight="800">ISO</text></svg><div><div class="wd-cert-title">ISO 9001</div><div class="wd-cert-sub">Quality Assured</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" stroke="#34d399" stroke-width="1.6" fill="rgba(6,78,59,0.45)"/><text x="20" y="15.5" text-anchor="middle" fill="#6ee7b7" font-family="Inter,sans-serif" font-size="5.5" font-weight="700">AICPA</text><text x="20" y="23.5" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="8.5" font-weight="800">SOC 2</text><text x="20" y="29.8" text-anchor="middle" fill="#a7f3d0" font-family="Inter,sans-serif" font-size="5" font-weight="700">TYPE II</text></svg><div><div class="wd-cert-title">SOC 2 Type II</div><div class="wd-cert-sub">AICPA Trust Controls</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><path d="M20 3L34 8.5V19.5C34 28.2 27.9 34.8 20 37.5C12.1 34.8 6 28.2 6 19.5V8.5L20 3Z" fill="rgba(30,41,59,0.85)" stroke="#f59e0b" stroke-width="1.5"/><rect x="11" y="11" width="18" height="2.4" rx="1" fill="#f97316"/><rect x="11" y="14.2" width="18" height="2.4" rx="1" fill="#ffffff"/><rect x="11" y="17.4" width="18" height="2.4" rx="1" fill="#22c55e"/><text x="20" y="28.5" text-anchor="middle" fill="#fef3c7" font-family="Inter,sans-serif" font-size="7.2" font-weight="800">DPDP</text></svg><div><div class="wd-cert-title">DPDP Act 2023</div><div class="wd-cert-sub">India Data Privacy</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" fill="rgba(30,58,138,0.65)" stroke="#fbbf24" stroke-width="1.5"/><text x="20" y="22.8" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="7.5" font-weight="800">GDPR</text></svg><div><div class="wd-cert-title">GDPR Ready</div><div class="wd-cert-sub">EU Privacy Standard</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" fill="rgba(15,23,42,0.85)" stroke="#a78bfa" stroke-width="1.5"/><path d="M12 16L20 11L28 16H12Z" fill="#c4b5fd"/><rect x="13.5" y="17.5" width="2.2" height="7" rx="0.5" fill="#e2e8f0"/><rect x="18.9" y="17.5" width="2.2" height="7" rx="0.5" fill="#e2e8f0"/><rect x="24.3" y="17.5" width="2.2" height="7" rx="0.5" fill="#e2e8f0"/><rect x="11.5" y="25.8" width="17" height="2.2" rx="0.8" fill="#a78bfa"/></svg><div><div class="wd-cert-title">RBI Compliant</div><div class="wd-cert-sub">KYC &amp; Audit Ready</div></div></div>
        </div>
        <div class="wd-footer-bottom">
            <span>© 2026 Watch Dog AI. All rights reserved. watchdogai.in</span>
            <span>256-bit TLS 1.3 Encrypted • Enterprise Legal Intelligence</span>
        </div>
    </footer>
</body>
</html>"""
    return HTMLResponse(
        content=page_html,
        status_code=200,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/litigation-search")
def page_litigation_search():
    return _render_content_doc_page("litigation-search")


@app.get("/company-verification")
def page_company_verification():
    return _render_content_doc_page("company-verification")


@app.get("/api-documentation")
def page_api_documentation():
    return _render_content_doc_page("api-documentation")


@app.get("/bulk-search")
def page_bulk_search():
    return _render_content_doc_page("bulk-search")


@app.get("/about-us")
def page_about_us():
    return _render_content_doc_page("about-us")


@app.get("/careers")
def page_careers():
    return _render_content_doc_page("careers")


@app.get("/blog")
def page_blog():
    return _render_content_doc_page("blog")


@app.get("/contact-support")
def page_contact_support():
    return _render_content_doc_page("contact-support")


@app.get("/dpdp-compliance")
def page_dpdp_compliance():
    return _render_content_doc_page("dpdp-compliance")


@app.get("/refund-policy")
def page_refund_policy():
    return _render_content_doc_page("refund-policy")

@app.get("/{filename}.pdf")
@app.get("/orders/{filename}.pdf")
@app.get("/api/orders/{filename}.pdf")
def serve_pdf(
    filename: str,
    request: Request,
    cnr: Optional[str] = None,
    order_date: Optional[str] = None,
    order_type: Optional[str] = None,
    current_user: str = Depends(get_current_user),
):
    # SEC-003: Require authenticated paid/admin user + strict path traversal containment
    _require_paid_user(current_user)

    from pathlib import Path as _Path
    clean_fn = os.path.basename((filename or "").strip())
    if clean_fn.lower().endswith(".pdf"):
        clean_fn = clean_fn[:-4]
    if not clean_fn or not re.match(r"^[A-Za-z0-9._-]{1,120}$", clean_fn) or ".." in clean_fn:
        raise HTTPException(status_code=400, detail="Invalid document filename.")

    # 1. Check if a physical PDF file exists inside strictly allowed directories
    allowed_dirs = [
        _Path(ROOT_DIR).resolve(),
        (_Path(ROOT_DIR) / "orders").resolve(),
        _Path(FRONTEND_DIR).resolve(),
        (_Path(ROOT_DIR) / "downloads").resolve(),
    ]
    for base_dir in allowed_dirs:
        candidate = (base_dir / f"{clean_fn}.pdf").resolve()
        try:
            if candidate.is_relative_to(base_dir) and candidate.is_file():
                return FileResponse(str(candidate), media_type="application/pdf", headers={"Cache-Control": "private, no-store"})
        except Exception:
            continue

    # 2. Dynamic generation of Certified Judicial Order PDF
    try:
        try:
            from api.services.order_pdf_service import generate_order_pdf
        except ImportError:
            from services.order_pdf_service import generate_order_pdf

        pdf_bytes = generate_order_pdf(
            filename=f"{clean_fn}.pdf",
            cnr=cnr,
            order_date_hint=order_date,
            order_type_hint=order_type
        )
        if pdf_bytes:
            headers = {
                "Content-Disposition": f'inline; filename="{clean_fn}.pdf"',
                "Cache-Control": "private, no-store"
            }
            return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)
    except Exception as e:
        print(f"[serve_pdf] Error generating PDF for {clean_fn}: {e}")

    raise HTTPException(status_code=404, detail="Order document not found")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    from fastapi.responses import Response
    return Response(content=b"", media_type="image/x-icon")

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

es = Elasticsearch(ES_URL, request_timeout=0.2, max_retries=0)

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
        try:
            from api.auth import create_access_token
        except ImportError:
            from auth import create_access_token
        import urllib.request
        import json
        
        # Prepare payload with canonical state name normalization for live Elasticsearch query
        payload_copy = dict(payload)
        if payload_copy.get("state"):
            clean_st = re.sub(r'[^a-zA-Z0-9]', '', str(payload_copy["state"]).lower())
            if clean_st in CANONICAL_STATES_MAP:
                payload_copy["state"] = CANONICAL_STATES_MAP[clean_st]

        token = create_access_token({"sub": user_email or "dev_user"})
        live_base = (os.getenv("LIVE_API_BASE_URL")).strip().rstrip("/")
        url = f"{live_base}{endpoint}"
        req_obj = urllib.request.Request(
            url,
            data=json.dumps(payload_copy).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}"
            }
        )
        print(f"[DEV FALLBACK] Local ES unreachable. Forwarding {endpoint} to live server ({url})...")
        with urllib.request.urlopen(req_obj, timeout=1.2) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception as proxy_err:
        print(f"[LIVE PROXY FALLBACK FAILED] {proxy_err}. Circuit breaker active for 1800s.")
        _LIVE_PROXY_OFFLINE_UNTIL = time.time() + 1800.0  # Skip proxying for 30 minutes
    return None

class SearchRequest(BaseModel):
    name: Optional[str] = ""
    state: Optional[str] = None
    district: Optional[str] = None
    registration_date: Optional[str] = None
    cnr: Optional[str] = None
    court_type: Optional[str] = "all"
    page: int = 1
    size: Optional[int] = 20
    petitioner: Optional[bool] = False
    respondent: Optional[bool] = False
    threshold: Optional[float] = None
    # Optional neutral candidate disambiguation clues (processed silently in background)
    father_name: Optional[str] = None
    age: Optional[int] = None
    location_hint: Optional[str] = None

class SuggestRequest(BaseModel):
    name: str
    field: Optional[str] = "party_name"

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

_DISTRICTS_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "districts_cache.json")
_DISTRICTS_MEMORY_CACHE: Dict[str, List[str]] = {}
if os.path.exists(_DISTRICTS_CACHE_FILE):
    try:
        with open(_DISTRICTS_CACHE_FILE, "r", encoding="utf-8") as _dcf:
            _loaded_dc = json.load(_dcf)
            if isinstance(_loaded_dc, dict):
                _DISTRICTS_MEMORY_CACHE.update(_loaded_dc)
    except Exception as _dc_err:
        print(f"[Locations Cache Warning] Could not load districts_cache.json: {_dc_err}")


_PUBLIC_STATS_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_PUBLIC_STATS_LOCK = threading.Lock()
_PUBLIC_STATS_TTL = 30.0  # 30-second micro-cache; stays live on page refresh without hammering PG


def _format_compact_count(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B+"
    if n >= 10_000_000:
        return f"{n / 1_000_000:.1f}M+"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M+"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K+"
    return f"{n:,}"


def _query_pg_table_stats(db_url: Optional[str]) -> List[tuple]:
    if not db_url:
        return []
    from urllib.parse import urlparse
    u = urlparse(db_url)
    conn = psycopg2.connect(
        user=u.username,
        password=u.password,
        host=u.hostname,
        port=u.port or 5432,
        database=u.path.lstrip("/"),
        sslmode="require",
        connect_timeout=8,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT n.nspname, c.relname, GREATEST(c.reltuples::bigint, 0)
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p')
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                """
            )
            return cur.fetchall()
    finally:
        conn.close()


@app.get("/api/public/stats")
def get_public_platform_stats():
    """
    Returns live database record counts across Courts, Voter Rolls, MCA,
    OpenSanctions, and MyNeta for the landing page stats bar (10-min cache).
    """
    now = time.time()
    with _PUBLIC_STATS_LOCK:
        if _PUBLIC_STATS_CACHE["data"] and (now - _PUBLIC_STATS_CACHE["ts"] < _PUBLIC_STATS_TTL):
            return _PUBLIC_STATS_CACHE["data"]

    try:
        main_rows = _query_pg_table_stats(os.getenv("DATABASE_URL"))

        dc_count = sum(r for s, _, r in main_rows if s == "district_courts")
        hc_count = sum(r for s, _, r in main_rows if s == "high_court")
        sc_count = sum(r for s, t, r in main_rows if s == "supreme_court" and t == "all_cases")
        ec_live_count = sum(r for s, t, r in main_rows if s == "lexisearch" and t == "ecourts_live_records")
        courts_total = dc_count + hc_count + sc_count + ec_live_count

        mca_count = sum(r for s, t, r in main_rows if s == "lexisearch" and t == "mca_records")
        os_count = sum(r for s, t, r in main_rows if s == "lexisearch" and t == "opensanctions_records")
        myneta_count = sum(r for s, t, r in main_rows if s == "lexisearch" and t == "myneta_records")
        aml_corp_total = mca_count + os_count + myneta_count

        courts_tables = sum(
            1 for s, t, _ in main_rows
            if s in ("district_courts", "high_court")
            or (s == "supreme_court" and t == "all_cases")
            or (s == "lexisearch" and t == "ecourts_live_records")
        )

        payload = {
            "success": True,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "counts": {
                "courts_records": courts_total,
                "aml_corporate_records": aml_corp_total,
                "mca_records": mca_count,
                "opensanctions_records": os_count,
                "myneta_records": myneta_count,
                "courts_tables": courts_tables,
            },
            "formatted": {
                "courts_records": _format_compact_count(courts_total),
                "aml_corporate_records": _format_compact_count(aml_corp_total),
            },
        }
        with _PUBLIC_STATS_LOCK:
            _PUBLIC_STATS_CACHE["ts"] = now
            _PUBLIC_STATS_CACHE["data"] = payload
        return payload
    except Exception as exc:
        with _PUBLIC_STATS_LOCK:
            if _PUBLIC_STATS_CACHE["data"]:
                return _PUBLIC_STATS_CACHE["data"]
        return {
            "success": False,
            "error": str(exc),
        }


@app.get("/api/locations/states")
def list_all_states():
    """Returns the complete canonical list of all 36 Indian States & Union Territories."""
    return {"success": True, "states": _ALL_INDIAN_STATES_LIST}


@app.get("/api/locations/districts")
def list_districts_for_state(state: Optional[str] = None):
    """Returns the complete sorted list of distinct court districts for the given state (cached in memory)."""
    if not state or not state.strip():
        return {"success": True, "state": "", "districts": []}

    clean_key = re.sub(r'[^a-z0-9]', '', state.strip().lower())
    canonical_state = CANONICAL_STATES_MAP.get(clean_key, state.strip())
    slug = re.sub(r'[^a-z0-9]+', '_', canonical_state.lower()).strip('_')

    if slug in _DISTRICTS_MEMORY_CACHE:
        return {"success": True, "state": canonical_state, "districts": _DISTRICTS_MEMORY_CACHE[slug], "cached": True}

    districts: List[str] = []
    for _conn_fn in (get_voter_db_connection, get_db_connection):
        if districts:
            break
        conn = _conn_fn()
        if not conn:
            continue
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = 'district_courts' AND table_name = %s LIMIT 1;",
                    (slug,),
                )
                if not cur.fetchone():
                    continue
                cur.execute(
                    f"""
                    SELECT DISTINCT TRIM(district_name) AS d
                    FROM district_courts.{slug}
                    WHERE district_name IS NOT NULL AND TRIM(district_name) <> ''
                    ORDER BY d ASC;
                    """
                )
                rows = cur.fetchall()
                districts = [str(r[0]).strip() for r in rows if r and r[0] and str(r[0]).strip().lower() not in ("unknown", "none", "null", "na", "n/a")]
        except Exception as e:
            print(f"[Locations API Warning] District fetch error for {slug}: {e}")
        finally:
            conn.close()

    if not districts and slug in _FALLBACK_DISTRICTS_MAP:
        districts = list(_FALLBACK_DISTRICTS_MAP[slug])

    if districts:
        _DISTRICTS_MEMORY_CACHE[slug] = districts

    return {"success": True, "state": canonical_state, "districts": districts, "cached": False}

@app.post("/search")
def search_records(
    req: SearchRequest, 
    background_tasks: BackgroundTasks = BackgroundTasks(),
    current_user: str = Depends(get_current_user),
    log_query_type: Optional[str] = "interactive_search"
):
    global _LOCAL_ES_OFFLINE_UNTIL
    start_time = time.time()

    # Normalize whitespace on all string search inputs so extra spaces / casing never miss records
    import re as _norm_re
    if req.name:
        req.name = _norm_re.sub(r'\s+', ' ', req.name).strip()
    if req.state:
        req.state = _norm_re.sub(r'\s+', ' ', req.state).strip()
    if req.district:
        req.district = _norm_re.sub(r'\s+', ' ', req.district).strip()
    if req.cnr:
        req.cnr = _norm_re.sub(r'\s+', '', req.cnr).strip().upper()
    if req.father_name:
        req.father_name = _norm_re.sub(r'\s+', ' ', req.father_name).strip()
    if req.location_hint:
        req.location_hint = _norm_re.sub(r'\s+', ' ', req.location_hint).strip()

    if (not req.name or len(req.name.strip()) < 2) and (not req.cnr or len(req.cnr.strip()) < 5):
        raise HTTPException(status_code=400, detail="Must provide at least a name (2+ chars) or CNR (5+ chars)")
        
    if req.registration_date:
        try:
            from api.query_builder import parse_date_range
        except ImportError:
            from query_builder import parse_date_range
            
        if not parse_date_range(req.registration_date):
            raise HTTPException(
                status_code=400,
                detail="Please provide a valid year (e.g. 2021), year range (e.g. 2018-2022), or exact date (YYYY-MM-DD)."
            )

    if log_query_type == "interactive_search":
        _check_api_burst_rate_limit(current_user, "search", _env_int("SEARCH_RATE_LIMIT_PER_MIN", 30))
        _check_monthly_search_quota(current_user)
        
    try:
        cache_params = req.model_dump()
        cache_key = generate_cache_key("search", cache_params)
        
        cached_data = get_cached_result(cache_key)
        if cached_data:
            cached_data["cached"] = True
            cached_data["search_time_ms"] = round((time.time() - start_time) * 1000, 2)
            if log_query_type:
                q_term = req.name or req.cnr
                cached_recs = cached_data.get("data", []) if isinstance(cached_data, dict) else []
                crim_recs = [r for r in cached_recs if _is_criminal_record_py(r)]
                has_crim = len(crim_recs) > 0
                cached_risk = "high" if has_crim else "low"
                any_pend = any(
                    any(term in str(r.get("case_status") or r.get("status") or "").lower() for term in ("pending", "active", "hearing", "stage", "trial", "pre-trial"))
                    for r in crim_recs
                )
                cached_status = ("pending" if any_pend else "disposed") if has_crim else "clear"
                search_id_val, _ = log_query(current_user, log_query_type, req.state, cached_risk, search_query=q_term, details="Cached Lookup", case_status=cached_status)
                cached_out = dict(cached_data)
                cached_out["search_id"] = search_id_val
                return _apply_paywall_redaction(cached_out, current_user)
            return _apply_paywall_redaction(cached_data, current_user)

        es_query = build_es_query(cache_params)
        page_size = getattr(req, 'size', 20) or 20
        from_index = (req.page - 1) * page_size
        
        # Master query key independent of page offset for instant pagination (<1ms)
        master_params = {k: v for k, v in cache_params.items() if k not in ("page", "size")}
        master_cache_key = generate_cache_key("master_search", master_params)

        # If user is loading subsequent pages (page 2, 3...) serve from instant in-memory cache
        if req.page > 1:
            cached_master = get_cached_result(master_cache_key)
            if cached_master and isinstance(cached_master, dict):
                master_records = cached_master.get("records", [])
                master_total_hits = cached_master.get("total_hits", len(master_records))
                if from_index < len(master_records):
                    page_records = master_records[from_index : from_index + page_size]
                    has_more_records = (from_index + page_size) < len(master_records) or master_total_hits > (from_index + page_size)
                    print(f"[Instant Pagination] Serving Page {req.page} ({len(page_records)} records) from memory cache (<1ms)")
                    return _apply_paywall_redaction({
                        "success": True,
                        "data": page_records,
                        "total": len(master_records),
                        "total_indexed": max(master_total_hits, len(master_records)),
                        "page": req.page,
                        "hasMore": has_more_records,
                        "search_time_ms": round((time.time() - start_time) * 1000, 2),
                        "cached": True
                    }, current_user)

        # Determine if we have a filter active (exclusive Petitioner or Respondent or Threshold or Date filter)
        is_petitioner_active = bool(req.petitioner) and not bool(req.respondent)
        is_respondent_active = bool(req.respondent) and not bool(req.petitioner)
        has_threshold_filter = req.threshold is not None and req.threshold > 0
        has_date_filter = bool(req.registration_date and req.registration_date.strip())
        is_filtered_search = is_petitioner_active or is_respondent_active or has_threshold_filter or has_date_filter

        es_size = 100 if is_filtered_search else 20
        es_from = 0 if is_filtered_search else from_index

        # 0. Select Target Index
        target_index = INDEX_PATTERN
        if req.court_type == "district":
            target_index = "court_records,ecourts_live_records"
        elif req.court_type == "high":
            target_index = "high_court_records,ecourts_live_records"
        elif req.court_type == "supreme":
            target_index = "supreme_court_records"

        # 0.5 Kick off eCourts API fetch (gated by Paid-Only + Automatic Sync-TTL) AND silent background identity resolution in parallel (page 1)
        _ecourts_future = None
        _ecourts_sync_key = None
        search_query_term = req.name.strip() if req.name and len(req.name.strip()) >= 2 else (req.cnr.strip() if req.cnr and len(req.cnr.strip()) >= 5 else None)
        if req.page == 1 and search_query_term and LIVE_SYNC_ENABLED:
            _should_sync, _sync_reason, _ecourts_sync_key = _should_trigger_ecourts_live_sync(
                query_term=search_query_term,
                current_user=current_user,
                log_query_type=log_query_type,
                is_petitioner=is_petitioner_active,
                is_respondent=is_respondent_active,
                registration_date=req.registration_date,
            )
            if _should_sync:
                _ecourts_future = _ecourts_executor.submit(
                    sync_fetch_ecourts, search_query_term, is_petitioner_active, is_respondent_active
                )
            else:
                print(f"[eCourts Sync-TTL] Skipped live API for '{search_query_term[:40]}' (reason={_sync_reason})")

        _bg_identity_future = None
        _has_identity_clue = bool(
            (req.father_name and req.father_name.strip())
            or req.age is not None
            or (req.location_hint and req.location_hint.strip())
        )
        if req.page == 1 and req.name and len(req.name.strip()) >= 2 and _has_identity_clue and current_user != "public_preview@watchdog.ai":
            _bg_identity_future = _ecourts_executor.submit(
                search_voter_profiles,
                req.name,
                req.state,
                req.district,
                None,
                req.father_name,
                req.age,
                req.location_hint,
                5,
            )

        # 1. Multi-Index Search
        all_hits = []
        total_hits = 0
        final_records = []
        
        now_ts = time.time()
        es_is_available = now_ts >= _LOCAL_ES_OFFLINE_UNTIL
        if es_is_available:
            try:
                es_response = es.search(
                    index=target_index,
                    ignore_unavailable=True,
                    query=es_query,
                    from_=es_from,
                    size=es_size,
                    source=["cnr", "diary_number", "case_type"],
                    track_total_hits=True
                )
                all_hits = es_response["hits"]["hits"]
                total_hits = es_response["hits"]["total"]["value"]
            except Exception as es_search_err:
                _LOCAL_ES_OFFLINE_UNTIL = time.time() + 600.0
                print(f"[Local ES Note] Local ES offline (circuit breaker 600s): {es_search_err}")
                es_is_available = False

        if not es_is_available or not all_hits:
            # Fetch historical search records from live VM fallback (strip voter-only keys)
            _voter_only_keys = {"voter_id", "father_name", "age", "location_hint", "use_voter_match", "selected_voter"}
            vm_payload = {k: v for k, v in req.model_dump().items() if k not in _voter_only_keys}
            vm_response = _proxy_to_live_api("/search", vm_payload, current_user)
            if vm_response and vm_response.get("success"):
                vm_data = vm_response.get("data", [])
                total_hits = vm_response.get("total", len(vm_data))
                for r in vm_data:
                    final_records.append(r)
                print(f"[VM Fallback] Fetched {len(vm_data)} records from live VM (Total in index: {total_hits})")

            # Direct PostgreSQL GIN search_vector fallback when both local ES and VM proxy are unavailable
            _pre_resolved_identity_profile = None
            if not final_records and (req.name or req.cnr):
                try:
                    import re as _pg_re
                    import difflib as _pg_difflib

                    # Fix #2: If user provided Father/Age/Pin clues and no explicit district, await the fast
                    # (~50ms) background identity lookup FIRST so PG queries the exact resolved district!
                    _has_clue_for_pg = bool(
                        (req.father_name and req.father_name.strip())
                        or req.age is not None
                        or (req.location_hint and req.location_hint.strip())
                    )
                    effective_pg_district = (req.district or "").strip()
                    if _has_clue_for_pg and not effective_pg_district and _bg_identity_future:
                        try:
                            _v_pre = _bg_identity_future.result(timeout=2.5)
                            _bg_identity_future = None  # consumed
                            if isinstance(_v_pre, dict):
                                _cands = _v_pre.get("candidates", []) or []
                                if len(_cands) == 1:
                                    _pre_resolved_identity_profile = _cands[0]
                                elif len(_cands) > 1 and _cands[0].get("candidate_match_score", 0) >= 60.0:
                                    _pre_resolved_identity_profile = _cands[0]
                            if _pre_resolved_identity_profile and _pre_resolved_identity_profile.get("district"):
                                effective_pg_district = str(_pre_resolved_identity_profile["district"]).strip()
                        except Exception as _pre_err:
                            print(f"[Background Identity Pre-Resolve Note] {_pre_err}")

                    # Use shared warm PostgreSQL connection pool (0ms SSL handshake + strict 2.5s statement timeout)
                    try:
                        from api.services.pg_pool import get_pg_conn
                    except ImportError:
                        from services.pg_pool import get_pg_conn

                    with get_pg_conn() as pg_conn:
                        if pg_conn:
                            with pg_conn.cursor(cursor_factory=RealDictCursor) as pg_cur:
                                pg_cur.execute("SET LOCAL statement_timeout = '2500ms';")
                                target_pg_table = "lexisearch.court_records"
                                if req.state and req.state.strip():
                                    clean_st_key = _pg_re.sub(r'[^a-z0-9]', '', req.state.strip().lower())
                                    canonical_st = CANONICAL_STATES_MAP.get(clean_st_key, req.state.strip())
                                    st_slug = _pg_re.sub(r'[^a-z0-9]+', '_', canonical_st.lower()).strip('_')
                                    pg_cur.execute(
                                        "SELECT 1 FROM information_schema.tables WHERE table_schema = 'district_courts' AND table_name = %s LIMIT 1;",
                                        (st_slug,)
                                    )
                                    if pg_cur.fetchone():
                                        target_pg_table = f"district_courts.{st_slug}"

                                pg_where = []
                                pg_params = []
                                if req.cnr and req.cnr.strip():
                                    pg_where.append("UPPER(cnr) LIKE %s")
                                    pg_params.append(f"%{req.cnr.strip().upper()}%")
                                elif req.name and req.name.strip():
                                    ts_clean_name = _pg_re.sub(r'[.\-_/]+', ' ', req.name.strip())
                                    pg_where.append("search_vector @@ plainto_tsquery('english', %s)")
                                    pg_params.append(ts_clean_name)

                                if effective_pg_district:
                                    pg_where.append("district_name ILIKE %s")
                                    pg_params.append(f"%{effective_pg_district}%")

                                pg_sql = f"SELECT * FROM {target_pg_table} WHERE {' AND '.join(pg_where)} LIMIT 60;"
                                pg_cur.execute(pg_sql, tuple(pg_params))
                                pg_rows = pg_cur.fetchall()

                                if not pg_rows and effective_pg_district and len(pg_where) > 1:
                                    pg_cur.execute(
                                        f"SELECT * FROM {target_pg_table} WHERE {pg_where[0]} LIMIT 60;",
                                        (pg_params[0],)
                                    )
                                    pg_rows = pg_cur.fetchall()

                                q_norm = _pg_re.sub(r'\s+', ' ', _pg_re.sub(r'[.\-_/]+', ' ', (req.name or '').lower())).strip()
                                q_compact = _pg_re.sub(r'[^a-z0-9]', '', q_norm)
                                q_tokens = [t for t in _pg_re.findall(r'[a-z]+', q_norm) if len(t) > 1]
                                for row in pg_rows:
                                    rec = dict(row)
                                    rec.pop("search_vector", None)
                                    if "state_code" in rec and "state_name" not in rec:
                                        rec["state_name"] = rec["state_code"]
                                    if rec.get("case_type"):
                                        rec["case_type"] = str(rec["case_type"]).upper()
                                    else:
                                        cn_upper = str(rec.get("case_number") or "").upper()
                                        if "CRIMINAL" in cn_upper or "CR." in cn_upper or "FIR" in cn_upper or _is_criminal_record_py(rec):
                                            rec["case_type"] = "CRIMINAL"
                                        elif any(k in cn_upper for k in ("CIVIL", "SUIT", "ARBITRATION", "EXECUTION", "FAMILY", "RENT", "COMMERCIAL")):
                                            rec["case_type"] = "CIVIL"
                                    rec["source_index"] = "court_records"
                                    p_norm = _pg_re.sub(r'\s+', ' ', _pg_re.sub(r'[.\-_/]+', ' ', str(rec.get("party_name") or "").lower())).strip()
                                    p_compact = _pg_re.sub(r'[^a-z0-9]', '', p_norm)
                                    party_sides = _pg_re.split(r'\bvs\b|\bversus\b', p_norm)
                                    side_token_match = bool(q_tokens) and any(
                                        all(qt in set(_pg_re.findall(r'[a-z]+', side)) for qt in q_tokens)
                                        for side in party_sides
                                    )
                                    if req.cnr and not q_norm:
                                        rec["confidence"] = 100.0
                                    elif q_norm and (q_norm in p_norm or (len(q_compact) >= 5 and q_compact in p_compact)):
                                        rec["confidence"] = 95.0
                                    elif side_token_match:
                                        rec["confidence"] = 92.0
                                    elif q_norm:
                                        rec["confidence"] = round(_pg_difflib.SequenceMatcher(None, q_norm, p_norm).ratio() * 100.0, 1)
                                    else:
                                        rec["confidence"] = 90.0
                                    final_records.append(rec)

                                total_hits = max(total_hits, len(final_records))
                                print(f"[PG Direct Fallback] Fetched {len(final_records)} court records from {target_pg_table} (district='{effective_pg_district}')")
                except Exception as pg_fb_err:
                    print(f"[PG Direct Fallback Warning] {pg_fb_err}")
        
        if all_hits:
            max_score = (es_response.get("hits", {}).get("max_score") if 'es_response' in locals() else None) or 1.0
            
            # Group IDs by their source index to batch Postgres queries
            grouped_hits = {}
            for hit in all_hits:
                idx = hit["_index"]
                if idx not in grouped_hits: grouped_hits[idx] = []
                grouped_hits[idx].append(hit)

            conn = get_db_connection()
            if conn:
                try:
                    with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                        for idx, hits in grouped_hits.items():
                            table = TABLE_MAPPING.get(idx)
                            if not table: continue
                            
                            # Handle different ID columns (Supreme Court uses case_number/diary_number)
                            id_col = "cnr" if "supreme" not in table else "diary_number"
                            
                            def get_hit_id(hit):
                                if id_col == "diary_number":
                                    return hit["_source"].get("diary_number")
                                return hit["_source"].get("cnr") or hit["_source"].get("diary_number")

                            ids = [get_hit_id(h) for h in hits if get_hit_id(h)]
                            if not ids: continue

                            format_strings = ','.join(['%s'] * len(ids))
                            
                            cursor.execute(f"SELECT * FROM {table} WHERE {id_col} IN ({format_strings})", tuple(ids))
                            rows = cursor.fetchall()
                            
                            for row in rows:
                                # Normalize row to match our UI expectations
                                rec = dict(row)
                                if "state_code" in rec and "state_name" not in rec:
                                    rec["state_name"] = rec["state_code"]
                                # Normalize case_type to uppercase for consistent display
                                if rec.get("case_type"):
                                    rec["case_type"] = rec["case_type"].upper()
                                rec["source_index"] = idx
                                row_id = str(rec.get(id_col))
                                matching_hits = [h for h in hits if str(get_hit_id(h)) == row_id]
                                if matching_hits:
                                    hit = matching_hits[0]
                                    # Fallback: if DB row has no case_type, use ES indexed value
                                    if not rec.get("case_type") and hit["_source"].get("case_type"):
                                        rec["case_type"] = hit["_source"]["case_type"].upper()

                                    # Filter hydrated records by court_type if specified
                                    if req.court_type and req.court_type != "all" and rec.get("court_type") and rec.get("court_type") != req.court_type:
                                        continue
                                    # Filter hydrated records by state if specified
                                    if req.state and not _matches_state_filter(req.state, rec):
                                        continue

                                    # If pure CNR search without name, assign 100% confidence directly
                                    if (not req.name or not req.name.strip()) and req.cnr:
                                        rec["confidence"] = 100.0
                                        final_records.append(rec)
                                        continue

                                    # Absolute True String Distance Scoring with Band Rules
                                    import re
                                    import difflib
                                    
                                    query_name_str = str(req.name).lower().strip()
                                    party_name_str = str(rec.get("party_name", "")).lower().strip()
                                    
                                    def normalize_vs(s):
                                        patterns = [
                                            r'\bversus\b',
                                            r'\bv\.\s*s\.(?!\w)',
                                            r'\bv\.\s*s\b',
                                            r'\bv\s*/\s*s\b',
                                            r'(?<=[a-zA-Z])v/s(?=[a-zA-Z])',
                                            r'(?<=[a-zA-Z])v/s\b',
                                            r'\bv/s(?=[a-zA-Z])',
                                            r'\bvs\.(?!\w)',
                                            r'\bvs\b',
                                            r'(?<=[a-zA-Z])vs(?=[a-zA-Z])',
                                            r'(?<=[a-zA-Z])vs\b',
                                            r'\bvs(?=[a-zA-Z])',
                                            r'\bv\.(?!\w)',
                                            r'\bv\b'
                                        ]
                                        combined_pattern = '|'.join(patterns)
                                        return re.sub(combined_pattern, ' vs ', s, flags=re.IGNORECASE).strip()

                                    query_normalized = normalize_vs(query_name_str)
                                    party_normalized = normalize_vs(party_name_str)

                                    def get_band_score(q, t):
                                        if not q or not t:
                                            return 0.0
                                        q = q.strip()
                                        t = t.strip()
                                        if q == t:
                                            return 100.0
                                        if q in t or t in q:
                                            # Substring match (90-94% band based on noise)
                                            len_ratio = min(len(q), len(t)) / max(len(q), len(t), 1)
                                            return 90.0 + (4.9 * len_ratio)
                                        # Typos or fuzzy match (Cap at 89.9%)
                                        base = difflib.SequenceMatcher(None, q, t).ratio() * 100
                                        return 89.9 if base >= 90.0 else base

                                    # 1. Compare based on active filters
                                    if is_petitioner_active:
                                        p_parts = [p.strip() for p in party_normalized.split(' vs ') if p.strip()]
                                        petitioner_part = p_parts[0] if p_parts else ""
                                        q_parts = [q.strip() for q in query_normalized.split(' vs ') if q.strip()]
                                        q_name = q_parts[0] if q_parts else query_normalized
                                        
                                        score = get_band_score(q_name, petitioner_part)
                                        if score >= 40.0:
                                            rec["confidence"] = round(score, 1)
                                            final_records.append(rec)
                                    elif is_respondent_active:
                                        p_parts = [p.strip() for p in party_normalized.split(' vs ') if p.strip()]
                                        if len(p_parts) >= 2:
                                            respondent_part = p_parts[1]
                                            q_parts = [q.strip() for q in query_normalized.split(' vs ') if q.strip()]
                                            q_name = q_parts[0] if q_parts else query_normalized
                                            
                                            score = get_band_score(q_name, respondent_part)
                                            if score >= 40.0:
                                                rec["confidence"] = round(score, 1)
                                                final_records.append(rec)
                                    else:
                                        # Compare full normalized strings first
                                        best_score = get_band_score(query_normalized, party_normalized)
                                        
                                        # Check split-by-vs comparison if applicable
                                        q_parts = [p.strip() for p in query_normalized.split(' vs ') if p.strip()]
                                        p_parts = [p.strip() for p in party_normalized.split(' vs ') if p.strip()]
                                        
                                        if len(q_parts) >= 2 and len(p_parts) >= 2:
                                            score_aligned_1 = get_band_score(q_parts[0], p_parts[0])
                                            score_aligned_2 = get_band_score(q_parts[1], p_parts[1])
                                            avg_aligned = (score_aligned_1 + score_aligned_2) / 2.0
                                            if avg_aligned > best_score:
                                                best_score = avg_aligned
                                                
                                            score_swapped_1 = get_band_score(q_parts[0], p_parts[1])
                                            score_swapped_2 = get_band_score(q_parts[1], p_parts[0])
                                            avg_swapped = (score_swapped_1 + score_swapped_2) / 2.0
                                            if avg_swapped > best_score:
                                                best_score = avg_swapped
                                        elif len(p_parts) >= 2:
                                            for part in p_parts:
                                                sub_parties = [sp.strip() for sp in part.split(',') if sp.strip()]
                                                if len(sub_parties) > 1:
                                                    for sp in sub_parties:
                                                        score = get_band_score(query_normalized, sp)
                                                        if score > best_score:
                                                            best_score = score
                                                else:
                                                    score = get_band_score(query_normalized, part)
                                                    if score > best_score:
                                                        best_score = score
                                        elif len(q_parts) >= 2:
                                            for part in q_parts:
                                                score = get_band_score(part, party_normalized)
                                                if score > best_score:
                                                    best_score = score

                                        rec["confidence"] = round(best_score, 1)
                                        final_records.append(rec)
                    conn.close()
                except Exception as db_err:
                    print(f"Hydration Error: {db_err}")
                    raise HTTPException(
                        status_code=500,
                        detail=f"Database hydration error: {db_err}"
                    )

        # 2. Collect parallel eCourts results (API call was fired before ES search)
        live_records_to_persist = []
        if _ecourts_future:
            try:
                raw_live_hits = _ecourts_future.result(timeout=3.0)
                if _ecourts_sync_key:
                    _record_ecourts_query_sync(_ecourts_sync_key, len(raw_live_hits or []))
                if raw_live_hits:
                    min_sim = float(os.getenv("ECOURTS_SIMILARITY_MIN_THRESHOLD", "75.0"))
                    scored_live_hits = filter_and_score_ecourts_records(
                        raw_results=raw_live_hits,
                        query_name=req.name,
                        is_petitioner=is_petitioner_active,
                        is_respondent=is_respondent_active,
                        min_similarity=min_sim
                    )
                    print(f"[eCourts Live Engine] {len(scored_live_hits)} of {len(raw_live_hits)} live records passed similarity threshold (>= {min_sim}%)")
                    for s_rec in scored_live_hits[:3]:
                        print(f"  -> Matched: '{s_rec.get('party_name', '')[:45]}' | Score: {s_rec.get('confidence')}% | Court: {s_rec.get('court_name', '')[:40]}")
                    
                    # Deduplicate against current ES hits and DB records via unique CNR
                    existing_cnrs = {str(h.get("_source", {}).get("cnr") or h.get("_source", {}).get("diary_number") or "").upper() for h in all_hits if h.get("_source")}
                    existing_cnrs.update({str(r.get("cnr") or r.get("diary_number") or "").upper() for r in final_records if r.get("cnr") or r.get("diary_number")})
                    
                    for live_rec in scored_live_hits:
                        live_cnr = str(live_rec.get("cnr") or "").upper()
                        if not live_cnr:
                            continue
                        # Apply state filter if user specified one
                        if req.state and not _matches_state_filter(req.state, live_rec):
                            continue
                        # Apply court_type filter if user specified one
                        if req.court_type and req.court_type != "all" and live_rec.get("court_type") != req.court_type:
                            continue
                        # Apply registration date / year filter if user specified one
                        if req.registration_date and not _matches_date_filter(req.registration_date, live_rec):
                            continue

                        if live_cnr in existing_cnrs:
                            # Upgrade existing record to Live Verified
                            for r in final_records:
                                if str(r.get("cnr") or r.get("diary_number") or "").upper() == live_cnr:
                                    r["source_index"] = "ecourts_live_records"
                                    r["source_table"] = "ecourts_live_records"
                                    r["is_live"] = True
                                    r["confidence"] = max(r.get("confidence", 0), live_rec.get("confidence", 0))
                                    if live_rec.get("next_hearing_date"):
                                        r["next_hearing_date"] = live_rec.get("next_hearing_date")
                                    if live_rec.get("case_status"):
                                        r["case_status"] = live_rec.get("case_status")
                                    if live_rec.get("court_name") and not r.get("court_name"):
                                        r["court_name"] = live_rec.get("court_name")
                                    if live_rec.get("establishment_name") and not r.get("establishment_name"):
                                        r["establishment_name"] = live_rec.get("establishment_name")
                                    if live_rec.get("state_name") and not r.get("state_name"):
                                        r["state_name"] = live_rec.get("state_name")
                                    if live_rec.get("district_name") and not r.get("district_name"):
                                        r["district_name"] = live_rec.get("district_name")
                                    break
                            live_records_to_persist.append(live_rec)
                        else:
                            final_records.append(live_rec)
                            live_records_to_persist.append(live_rec)
                            existing_cnrs.add(live_cnr)
            except Exception as ecourts_err:
                print(f"[eCourts Live Sync Warning] {ecourts_err}")

        # Schedule background persistence without blocking the search response
        if live_records_to_persist:
            if background_tasks:
                background_tasks.add_task(persist_ecourts_records, live_records_to_persist)
            else:
                import threading
                threading.Thread(target=persist_ecourts_records, args=(live_records_to_persist,), daemon=True).start()

        # 2.5 Silent background identity resolution (NEVER exposed to client response)
        active_identity_profile = locals().get("_pre_resolved_identity_profile")
        if not active_identity_profile and _bg_identity_future:
            try:
                v_res = _bg_identity_future.result(timeout=2.5)
                if isinstance(v_res, dict):
                    candidates = v_res.get("candidates", []) or []
                    if len(candidates) == 1:
                        active_identity_profile = candidates[0]
                    elif len(candidates) > 1:
                        top_c = candidates[0]
                        has_clue = bool(req.father_name or req.age is not None or req.location_hint or req.district)
                        if has_clue and top_c.get("candidate_match_score", 0) >= 60.0:
                            active_identity_profile = top_c
            except Exception as bg_err:
                print(f"[Background Identity Note] {bg_err}")

        # Fallback: build silent synthetic profile from manual clues for any state
        if not active_identity_profile:
            active_identity_profile = build_synthetic_voter_profile(
                name=req.name,
                state=req.state,
                district=req.district,
                father_name=req.father_name,
                age=req.age,
                location_hint=req.location_hint,
            )

        # If neither ES nor eCourts found records
        if not final_records and not all_hits:
            return {"success": True, "data": [], "total": 0, "search_time_ms": round((time.time() - start_time) * 1000, 2)}

        # Filter by threshold if requested
        if req.threshold is not None and req.threshold > 0:
            min_thresh_pct = req.threshold * 100.0 if req.threshold <= 1.0 else float(req.threshold)
            final_records = [r for r in final_records if r.get("confidence", 0) >= min_thresh_pct]

        # Filter by registration_date / year if requested
        if req.registration_date and req.registration_date.strip():
            final_records = [r for r in final_records if _matches_date_filter(req.registration_date.strip(), r)]

        # Filter by state if requested
        if req.state and req.state.strip():
            final_records = [r for r in final_records if _matches_state_filter(req.state.strip(), r)]

        # Apply silent background identity scoring across ALL records (ES/Postgres + live eCourts)
        _has_user_identity_clues = bool(
            (req.father_name and req.father_name.strip())
            or req.age is not None
            or (req.location_hint and req.location_hint.strip())
        )
        if active_identity_profile:
            final_records = apply_voter_identity_scoring(
                final_records,
                active_identity_profile,
                strict_narrow=_has_user_identity_clues,
            )
            if _has_user_identity_clues:
                is_filtered_search = True
        else:
            # Sort final list: Prioritize Live Verified records first, then highest confidence
            final_records.sort(key=lambda x: (
                1 if (x.get("source_index") == "ecourts_live_records" or x.get("source_table") == "ecourts_live_records" or x.get("is_live")) else 0,
                x.get("confidence", 0)
            ), reverse=True)

        total_filtered = len(final_records)
        if is_filtered_search and all_hits:
            page_records = final_records[from_index : from_index + page_size]
        elif is_filtered_search and not all_hits and len(final_records) > page_size:
            # If combining VM hits with eCourts hits on page 1
            page_records = final_records[from_index : from_index + page_size] if from_index < len(final_records) else final_records[:page_size]
        else:
            page_records = final_records

        import datetime as dt

        def _sanitize_val(v):
            if isinstance(v, (dt.datetime, dt.date)):
                return v.isoformat()
            if v is None or isinstance(v, (str, int, float, bool)):
                return v
            if isinstance(v, (list, tuple, set)):
                return [_sanitize_val(item) for item in v]
            if isinstance(v, dict):
                return {str(dk): _sanitize_val(dv) for dk, dv in v.items()}
            return str(v)

        def sanitize_record(rec):
            """Convert non-JSON-serializable values to safe types recursively preserving dicts and lists."""
            if not isinstance(rec, dict):
                return rec
            return {k: _sanitize_val(v) for k, v in rec.items()}

        page_records = [sanitize_record(r) for r in page_records]

        total_indexed_hits = max(total_hits, total_filtered, len(final_records))
        effective_total = total_filtered if is_filtered_search else max(total_hits, len(final_records))

        # Determine if more records exist on the database / server
        has_more_records = False
        if 'vm_response' in locals() and vm_response and vm_response.get("hasMore") is not None:
            has_more_records = bool(vm_response.get("hasMore"))
        elif total_hits > (from_index + page_size):
            has_more_records = True
        elif effective_total > (from_index + page_size):
            has_more_records = True

        response_data = {
            "success": True,
            "data": page_records,
            "total": effective_total,
            "total_indexed": total_indexed_hits,
            "page": req.page,
            "hasMore": has_more_records,
            "search_time_ms": round((time.time() - start_time) * 1000, 2),
            "cached": False
        }
        
        # Log search query with criminal litigation risk and case status
        if log_query_type:
            criminal_recs = [r for r in page_records if _is_criminal_record_py(r)] if page_records else []
            has_criminal = len(criminal_recs) > 0
            risk_level = "high" if has_criminal else "low"
            
            any_pending = any(
                any(term in str(r.get("case_status") or r.get("status") or "").lower() for term in ("pending", "active", "hearing", "stage", "trial", "pre-trial"))
                for r in criminal_recs
            )
            c_status = ("pending" if any_pending else "disposed") if has_criminal else "clear"
                
            q_term = req.name or req.cnr
            d_str = f"Court: {req.court_type or 'all'}, Match Threshold: {req.threshold or 90}%"
            if has_criminal:
                d_str += f", Criminal ({c_status.capitalize()})"
            search_id_val, _ = log_query(current_user, log_query_type, req.state, risk_level, search_query=q_term, details=d_str, case_status=c_status)
            response_data["search_id"] = search_id_val
        
        set_cached_result(cache_key, response_data)
        if final_records:
            set_cached_result(master_cache_key, {"records": final_records, "total_hits": total_indexed_hits}, ttl_seconds=1800)

        # Predictive prefetch: Asynchronously fetch next page ahead of time so 'Load More' is instant
        if has_more_records and req.page < 10:
            _prefetch_executor.submit(_prefetch_next_page, req.model_dump(), current_user)

        return _apply_paywall_redaction(response_data, current_user)
        
    except HTTPException as he:
        raise he
    except Exception as e:
        print(f"Search Error: {e}")
        fallback_res = _proxy_to_live_api("/search", req.model_dump(), current_user)
        if fallback_res is not None:
            if "total_indexed" not in fallback_res and "total" in fallback_res:
                fallback_res["total_indexed"] = fallback_res["total"]
            return fallback_res
        raise HTTPException(status_code=500, detail=str(e))

def _normalize_case_report_acts(val):
    if not val:
        return []
    if isinstance(val, str):
        val = val.strip()
        if (val.startswith("[") and val.endswith("]")) or (val.startswith("{") and val.endswith("}")):
            try:
                parsed = json.loads(val)
                return _normalize_case_report_acts(parsed)
            except Exception:
                pass
        if "|" in val:
            parts = [p.strip() for p in val.split("|", 1)]
            return [{"act": parts[0] or "Act Reference", "section": parts[1] if len(parts) > 1 else ""}]
        return [{"act": val, "section": ""}]
    if isinstance(val, list):
        res = []
        for x in val:
            if isinstance(x, dict):
                res.append({
                    "act": x.get("act") or x.get("actName") or x.get("description") or x.get("title") or "Act Reference",
                    "section": x.get("section") or x.get("sections") or x.get("sectionNumber") or ""
                })
            elif isinstance(x, str):
                res.extend(_normalize_case_report_acts(x))
        return res
    if isinstance(val, dict):
        return [{
            "act": val.get("act") or val.get("actName") or val.get("description") or val.get("title") or "Act Reference",
            "section": val.get("section") or val.get("sections") or val.get("sectionNumber") or ""
        }]
    return []

def _normalize_case_report_list(val, list_key=None):
    if not val:
        return []
    if isinstance(val, str):
        val = val.strip()
        if (val.startswith("[") and val.endswith("]")) or (val.startswith("{") and val.endswith("}")):
            try:
                parsed = json.loads(val)
                return _normalize_case_report_list(parsed, list_key=list_key)
            except Exception:
                pass
        return [{"title": val}]
    if isinstance(val, dict):
        if list_key and isinstance(val.get(list_key), list):
            return val[list_key]
        for candidate in ["files", "orders", "judgmentOrders", "interimOrders", "historyOfCaseHearings", "history", "data"]:
            if isinstance(val.get(candidate), list):
                return val[candidate]
        return [val]
    if isinstance(val, list):
        return val
    return []

def _normalize_case_report_strings(val):
    if not val:
        return []
    if isinstance(val, str):
        val = val.strip()
        if val.startswith("{") and val.endswith("}"):
            inner = val[1:-1].strip()
            return [x.strip().strip('"') for x in inner.split(",") if x.strip()]
        if val.startswith("[") and val.endswith("]"):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                pass
        return [val] if val else []
    if isinstance(val, list):
        clean = []
        for x in val:
            if isinstance(x, str):
                s = x.strip().strip('"')
                if s.startswith("{") and s.endswith("}"):
                    clean.extend([p.strip().strip('"') for p in s[1:-1].split(",") if p.strip()])
                elif s:
                    clean.append(s)
            elif x is not None:
                clean.append(str(x))
        return clean
    return []

def _normalize_case_report_dict(val):
    if not val:
        return {}
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}

@app.get("/api/case/report/{cnr}")
def get_case_report_endpoint(
    cnr: str,
    refresh: bool = False,
    current_user: str = Depends(get_current_user)
):
    """
    Returns the comprehensive case docket/report for a given CNR.
    1. Checks local DB cache (lexisearch.case_reports) unless refresh=True.
    2. Queries live eCourts Partner API if not cached or refresh requested.
    3. Upserts fresh data to lexisearch.case_reports and syncs status in lexisearch.ecourts_live_records.
    """
    clean_cnr = (cnr or "").strip().upper()
    if not clean_cnr or len(clean_cnr) < 5:
        raise HTTPException(status_code=400, detail="Invalid CNR format")

    _check_api_burst_rate_limit(current_user, "case_report", _env_int("CASE_REPORT_RATE_LIMIT_PER_MIN", 20))

    # Check caller subscription_status (any unpurchased role is blocked from viewing case reports)
    is_platform_admin = False
    try:
        conn = get_sqlite_conn()
        cur = conn.cursor()
        cur.execute("SELECT role, subscription_status FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        u_row = cur.fetchone()
        conn.close()
        if u_row:
            u_role = (u_row["role"] or "individual").lower()
            u_sub = (u_row["subscription_status"] or "unpurchased").strip().lower()
            if u_sub not in ("purchased", "subscribed"):
                raise HTTPException(
                    status_code=403,
                    detail="Upgrade required: Case reports are locked for unpurchased accounts."
                )
            if u_role in ["super_admin", "platform_admin"] or current_user.lower() in [
                "anandavelan50@gmail.com", "admin@brainlyn.com", "balasubramaniam.mohan@gmail.com"
            ]:
                is_platform_admin = True
    except HTTPException:
        raise
    except Exception:
        pass

    # 1. Check local DB cache if refresh is not forced
    if not refresh:
        cached_report = get_case_report_from_db(clean_cnr)
        if cached_report:
            raw_data = cached_report.get("raw_report")
            if isinstance(raw_data, str):
                try:
                    raw_data = json.loads(raw_data)
                except Exception:
                    raw_data = {}
            return {
                "success": True,
                "cached": True,
                "cnr": clean_cnr,
                "summary": {
                    "case_number": cached_report.get("case_number"),
                    "party_name": cached_report.get("party_name"),
                    "petitioner": cached_report.get("petitioner"),
                    "respondent": cached_report.get("respondent"),
                    "case_type": cached_report.get("case_type"),
                    "case_status": cached_report.get("case_status"),
                    "court_name": cached_report.get("court_name"),
                    "state_name": cached_report.get("state_name"),
                    "district_name": cached_report.get("district_name"),
                    "registration_date": str(cached_report.get("registration_date") or ""),
                    "filing_date": str(cached_report.get("filing_date") or ""),
                    "next_hearing_date": str(cached_report.get("next_hearing_date") or ""),
                    "decision_date": str(cached_report.get("decision_date") or ""),
                    "first_hearing_date": str(cached_report.get("first_hearing_date") or ""),
                    "judges": _normalize_case_report_strings(cached_report.get("judges")),
                    "petitioner_advocates": _normalize_case_report_strings(cached_report.get("petitioner_advocates")),
                    "respondent_advocates": _normalize_case_report_strings(cached_report.get("respondent_advocates"))
                },
                "hearing_history": _normalize_case_report_list(cached_report.get("hearing_history")),
                "orders": _normalize_case_report_list(cached_report.get("orders")),
                "files": _normalize_case_report_list(cached_report.get("files"), list_key="files"),
                "acts_sections": _normalize_case_report_acts(cached_report.get("acts_sections")),
                "ai_analysis": _normalize_case_report_dict(cached_report.get("ai_analysis")),
                "raw_report": raw_data if is_platform_admin else None,
                "updated_at": str(cached_report.get("updated_at") or "")
            }

    # 2. Fetch live docket from eCourts Partner Case API
    api_res = fetch_case_report_by_cnr(clean_cnr)
    if not api_res or (isinstance(api_res, dict) and api_res.get("error")):
        err_msg = (api_res or {}).get("message", "Case report not found on live eCourts portal")
        status_code = (api_res or {}).get("status_code", 404)
        
        # Check if DB has historical cached version to fall back to
        cached_fallback = get_case_report_from_db(clean_cnr)
        if cached_fallback:
            raw_data = cached_fallback.get("raw_report")
            if isinstance(raw_data, str):
                try:
                    raw_data = json.loads(raw_data)
                except Exception:
                    raw_data = {}
            return {
                "success": True,
                "cached": True,
                "cnr": clean_cnr,
                "warning": f"Live refresh failed ({err_msg}). Displaying cached report.",
                "summary": {
                    "case_number": cached_fallback.get("case_number"),
                    "party_name": cached_fallback.get("party_name"),
                    "petitioner": cached_fallback.get("petitioner"),
                    "respondent": cached_fallback.get("respondent"),
                    "case_type": cached_fallback.get("case_type"),
                    "case_status": cached_fallback.get("case_status"),
                    "court_name": cached_fallback.get("court_name"),
                    "state_name": cached_fallback.get("state_name"),
                    "district_name": cached_fallback.get("district_name"),
                    "registration_date": str(cached_fallback.get("registration_date") or ""),
                    "filing_date": str(cached_fallback.get("filing_date") or ""),
                    "next_hearing_date": str(cached_fallback.get("next_hearing_date") or ""),
                    "decision_date": str(cached_fallback.get("decision_date") or ""),
                    "first_hearing_date": str(cached_fallback.get("first_hearing_date") or ""),
                    "judges": _normalize_case_report_strings(cached_fallback.get("judges")),
                    "petitioner_advocates": _normalize_case_report_strings(cached_fallback.get("petitioner_advocates")),
                    "respondent_advocates": _normalize_case_report_strings(cached_fallback.get("respondent_advocates"))
                },
                "hearing_history": _normalize_case_report_list(cached_fallback.get("hearing_history")),
                "orders": _normalize_case_report_list(cached_fallback.get("orders")),
                "files": _normalize_case_report_list(cached_fallback.get("files"), list_key="files"),
                "acts_sections": _normalize_case_report_acts(cached_fallback.get("acts_sections")),
                "ai_analysis": _normalize_case_report_dict(cached_fallback.get("ai_analysis")),
                "raw_report": raw_data if is_platform_admin else None,
                "updated_at": str(cached_fallback.get("updated_at") or "")
            }
        raise HTTPException(status_code=status_code, detail=err_msg)

    # 3. Persist latest report and update database
    save_case_report(clean_cnr, api_res)

    # 4. Construct response
    data = api_res.get("data") or {}
    case_data = data.get("courtCaseData") or data.get("tribunalCaseData") or {}

    petitioners = case_data.get("petitioners") or []
    respondents = case_data.get("respondents") or []
    p_str = ", ".join(petitioners) if isinstance(petitioners, list) else str(petitioners)
    r_str = ", ".join(respondents) if isinstance(respondents, list) else str(respondents)
    party_title = f"{p_str} vs {r_str}" if (p_str and r_str) else (p_str or r_str or case_data.get("party_name") or "Unknown")

    return {
        "success": True,
        "cached": False,
        "cnr": clean_cnr,
        "summary": {
            "case_number": case_data.get("caseNumber"),
            "party_name": party_title,
            "petitioner": p_str or None,
            "respondent": r_str or None,
            "case_type": case_data.get("caseType"),
            "case_status": case_data.get("caseStatus"),
            "court_name": case_data.get("courtName"),
            "court_code": case_data.get("courtCode"),
            "state_name": case_data.get("state"),
            "district_name": case_data.get("district"),
            "registration_date": case_data.get("registrationDate"),
            "filing_date": case_data.get("filingDate"),
            "next_hearing_date": case_data.get("nextHearingDate"),
            "decision_date": case_data.get("decisionDate"),
            "first_hearing_date": case_data.get("firstHearingDate"),
            "case_duration_days": case_data.get("caseDurationDays"),
            "judges": _normalize_case_report_strings(case_data.get("judges")),
            "petitioner_advocates": _normalize_case_report_strings(case_data.get("petitionerAdvocates")),
            "respondent_advocates": _normalize_case_report_strings(case_data.get("respondentAdvocates"))
        },
        "hearing_history": _normalize_case_report_list(case_data.get("historyOfCaseHearings")),
        "orders": _normalize_case_report_list(case_data.get("judgmentOrders") or case_data.get("interimOrders")),
        "files": _normalize_case_report_list(data.get("files"), list_key="files"),
        "acts_sections": _normalize_case_report_acts(case_data.get("actsAndSections")),
        "ai_analysis": _normalize_case_report_dict(data.get("caseAiAnalysis")),
        "raw_report": api_res if is_platform_admin else None,
        "updated_at": str(time.strftime("%Y-%m-%dT%H:%M:%SZ"))
    }


# ──────────────────────────────────────────────────────────────────────────────
# OpenSanctions Local AML / PEP / Sanctions Screening Endpoint (Pattern A)
# ──────────────────────────────────────────────────────────────────────────────

class AMLScreenRequest(BaseModel):
    name: str
    dob: Optional[str] = None
    country: Optional[str] = "in"
    identifier: Optional[str] = None
    min_score: Optional[float] = 0.72
    size: Optional[int] = 25

@app.post("/api/aml/screen")
def aml_screen_subject(
    req: AMLScreenRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Screen a subject against locally synced OpenSanctions datasets
    (Elasticsearch primary with PostgreSQL fallback).
    """
    _require_paid_user(current_user)
    try:
        try:
            from api.services.opensanctions_service import screen_subject
        except ImportError:
            from services.opensanctions_service import screen_subject

        return screen_subject(
            name=req.name,
            dob=req.dob,
            country=req.country,
            identifier=req.identifier,
            min_score=req.min_score if req.min_score is not None else 0.72,
            size=req.size if req.size is not None else 25,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AML screening failed: {e}")


class MCAScreenRequest(BaseModel):
    name: str
    din: Optional[str] = None
    cin: Optional[str] = None
    min_score: Optional[float] = 0.78
    size: Optional[int] = 25

@app.post("/api/mca/screen")
def mca_screen_subject(
    req: MCAScreenRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Screen a subject or company against locally synced MCA Disqualified Directors,
    Defaulter Companies, Strike-Off, Dormant, Vanishing & MLM records (2.01M rows).
    """
    _require_paid_user(current_user)
    try:
        try:
            from api.services.mca_service import screen_mca
        except ImportError:
            from services.mca_service import screen_mca

        return screen_mca(
            name=req.name,
            din=req.din,
            cin=req.cin,
            min_score=req.min_score if req.min_score is not None else 0.78,
            size=req.size if req.size is not None else 25,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"MCA screening failed: {e}")


class DefaulterTribunalScreenRequest(BaseModel):
    name: str
    pan: Optional[str] = None
    din: Optional[str] = None
    cin: Optional[str] = None
    threshold: Optional[float] = 0.72
    limit: Optional[int] = 30


@app.post("/api/defaulters-tribunals/screen")
def defaulter_tribunal_screen_subject(
    req: DefaulterTribunalScreenRequest,
    current_user: str = Depends(get_current_user),
):
    """
    Screen a person or company against RBI/CIBIL ₹25L+ Suit-Filed Defaulters,
    2014-2025 All-Banks Wilful Defaulters, and Tribunal Cases (NGT).
    """
    _require_paid_user(current_user)
    try:
        try:
            from api.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
        except ImportError:
            from services.defaulter_tribunal_service import screen_defaulters_and_tribunals

        return screen_defaulters_and_tribunals(
            name=req.name,
            pan=req.pan,
            din=req.din,
            cin=req.cin,
            threshold=req.threshold if req.threshold is not None else 0.72,
            limit=req.limit if req.limit is not None else 30,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Defaulter & Tribunal screening failed: {e}")


# ──────────────────────────────────────────────────────────────────────────────
# Public Landing Page Teaser Preview (Zero-Data-Leak Paywall Gate)
# ──────────────────────────────────────────────────────────────────────────────
import secrets as _secrets
import threading as _threading

_PREVIEW_LOCK = _threading.Lock()
_PREVIEW_STORE: Dict[str, dict] = {}          # token -> {created_at, payload, counts, risk_level}
_PREVIEW_IP_HITS: Dict[str, List[float]] = {} # ip -> [timestamps]
_PREVIEW_TTL = 1800.0                         # 30 minutes
_PREVIEW_RATE_LIMIT = 15                      # max 15 preview searches / 60s per IP
_PREVIEW_RATE_WINDOW = 60.0

_PUBLIC_STATE_MAP = {
    "delhi": "Delhi",
    "maharashtra": "Maharashtra",
    "karnataka": "Karnataka",
    "tamilnadu": "Tamil Nadu",
    "up": "Uttar Pradesh",
    "gujarat": "Gujarat",
    "rajasthan": "Rajasthan",
    "westbengal": "West Bengal",
    "all": None,
    "": None,
}

_PUBLIC_COURT_MAP = {
    "district": "district",
    "high": "high",
    "highcourt": "high",
    "supreme": "supreme",
    "all": "all",
    "": "all",
}


class PublicPreviewRequest(BaseModel):
    search_type: str = "party"  # "party" | "case" | "cnr" | "company"
    query: str = ""
    party_type: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    court_type: Optional[str] = "all"
    case_category: Optional[str] = None
    year_filing: Optional[str] = None
    case_type: Optional[str] = None
    court_name: Optional[str] = None
    cin: Optional[str] = None
    scope: Optional[str] = None


def _check_public_preview_rate_limit(client_ip: str):
    now = time.time()
    with _PREVIEW_LOCK:
        hits = [t for t in _PREVIEW_IP_HITS.get(client_ip, []) if now - t < _PREVIEW_RATE_WINDOW]
        if len(hits) >= _PREVIEW_RATE_LIMIT:
            raise HTTPException(status_code=429, detail="Too many verification requests. Please wait a minute and try again.")
        hits.append(now)
        _PREVIEW_IP_HITS[client_ip] = hits


@app.get("/api/public/client-config")
def get_public_client_config():
    """Returns non-sensitive frontend feature flags controlled by .env."""
    env_flag = os.getenv("CONTENT_GUARD_ENABLED")
    if env_flag is not None:
        guard_enabled = env_flag.strip().lower() in ("true", "1", "yes", "on")
    else:
        guard_enabled = os.getenv("NODE_ENV", "development").strip().lower() in ("production", "prod")
    try:
        idle_timeout_minutes = max(1, int(os.getenv("IDLE_TIMEOUT_MINUTES", "15")))
    except ValueError:
        idle_timeout_minutes = 15
    return {
        "content_guard_enabled": guard_enabled,
        "idle_timeout_minutes": idle_timeout_minutes,
        "environment": os.getenv("NODE_ENV", "development"),
    }


@app.post("/api/public/preview-search")
def public_preview_search(req: PublicPreviewRequest, request: Request):
    """
    Public paywall teaser endpoint for Watch Dog AI landing page (all 4 tabs).
    Executes REAL backend queries across Indian Courts, OpenSanctions AML/PEP, and MCA,
    but strictly strips ALL PII and case details—returning ONLY aggregate counts,
    a high-level risk band, and an opaque preview_token for post-login unlock.
    """
    client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    _check_public_preview_rate_limit(client_ip)

    stype = (req.search_type or "party").strip().lower()
    if stype not in ("party", "case", "cnr", "company"):
        raise HTTPException(status_code=400, detail="Invalid search_type.")

    clean_q = re.sub(r"\s+", " ", (req.query or "")).strip()[:120]
    clean_cin = re.sub(r"[^A-Za-z0-9]", "", (req.cin or "")).upper()[:30]

    if len(clean_q) < 2 and len(clean_cin) < 5:
        raise HTTPException(status_code=400, detail="Please enter at least 2 characters to search.")

    norm_state = _PUBLIC_STATE_MAP.get((req.state or "").strip().lower(), (req.state or "").strip() or None)
    norm_court = _PUBLIC_COURT_MAP.get((req.court_type or "all").strip().lower(), "all")
    norm_dist = (req.district or "").strip()[:80] or None
    norm_year = (req.year_filing or "").strip()[:30] or None

    # Build SearchRequest for Indian Courts
    court_req = SearchRequest(
        name=clean_q if stype in ("party", "company", "case") else "",
        cnr=clean_q.upper() if stype == "cnr" else None,
        state=norm_state,
        district=norm_dist,
        registration_date=norm_year,
        court_type=norm_court,
        page=1,
        size=20,
        petitioner=(req.party_type == "petitioner"),
        respondent=(req.party_type == "respondent"),
    )

    norm_scope = (req.scope or "all").strip().lower()
    norm_category = (req.case_category or "").strip().lower()
    norm_case_type = (req.case_type or "").strip().upper()
    norm_court_name = (req.court_name or "").strip().lower()

    def _run_courts():
        if stype == "company" and (norm_scope.startswith("mca") or norm_scope == "aml"):
            return 0, 0
        try:
            res = search_records(
                req=court_req,
                background_tasks=BackgroundTasks(),
                current_user="public_preview@watchdog.ai",
                log_query_type=None,
            )
            if isinstance(res, dict):
                rows = res.get("results") or []
                if stype == "case" and norm_case_type:
                    rows = [r for r in rows if norm_case_type in str(r.get("case_type") or "").upper()]
                if stype == "case" and norm_court_name:
                    rows = [r for r in rows if norm_court_name in str(r.get("court_name") or r.get("establishment") or "").lower()]
                total = len(rows) if (stype == "case" and (norm_case_type or norm_court_name)) else int(res.get("total", len(rows)) or 0)
                crim = 0
                civil = 0
                for r in rows:
                    ct = str(r.get("case_type") or "").upper()
                    is_c = "CRIMINAL" in ct or bool(re.search(r"(?:^|[\s._/-])(CRL|CR\.?M|CRLP|CRLA|CRMP|CRMC|CC|CRA|BA|BAIL|SESSIONS|FIR|IPC|CRPC|NDPS|POCSO|SLP_CRL)(?:$|[\s._/-])", ct))
                    if is_c:
                        crim += 1
                    else:
                        civil += 1
                if norm_category == "criminal":
                    return crim, crim
                if norm_category == "civil":
                    return civil, 0
                return total, crim
        except Exception as e:
            print(f"[PublicPreview] Courts search warning: {e}")
        return 0, 0

    def _run_aml():
        if stype not in ("party", "company") or len(clean_q) < 2:
            return 0, False
        if stype == "company" and (norm_scope.startswith("mca") or norm_scope == "courts"):
            return 0, False
        try:
            try:
                from api.services.opensanctions_service import screen_subject
            except ImportError:
                from services.opensanctions_service import screen_subject
            res = screen_subject(name=clean_q, country="in", min_score=0.80, size=10)
            total = int(res.get("total_matches", 0) or 0)
            cats = res.get("category_counts") or {}
            high_flag = (cats.get("sanctions", 0) > 0) or (cats.get("crime", 0) > 0) or (cats.get("debarment", 0) > 0)
            return total, high_flag
        except Exception as e:
            print(f"[PublicPreview] AML search warning: {e}")
        return 0, False

    def _run_mca():
        if stype not in ("party", "company") or (len(clean_q) < 2 and len(clean_cin) < 5):
            return 0
        if stype == "company" and norm_scope in ("courts", "aml"):
            return 0
        try:
            try:
                from api.services.mca_service import screen_mca
            except ImportError:
                from services.mca_service import screen_mca
            res = screen_mca(name=clean_q or None, cin=clean_cin or None, min_score=0.80, size=15)
            if stype == "company" and norm_scope.startswith("mca:"):
                sub = norm_scope.split(":", 1)[1]
                cats = res.get("category_counts") or {}
                if sub == "disqualified":
                    return int(cats.get("Disqualified Directors", 0))
                if sub == "defaulter":
                    return int(cats.get("Defaulter Companies", 0)) + int(cats.get("Defaulter Directors", 0)) + int(cats.get("Defaulter Secretaries", 0))
                if sub == "strikeoff":
                    return int(cats.get("Companies under strike off", 0)) + int(cats.get("LLPs under strike off", 0)) + int(cats.get("Dormant Companies", 0)) + int(cats.get("Vanishing Companies", 0))
            return int(res.get("total_matches", 0) or 0)
        except Exception as e:
            print(f"[PublicPreview] MCA search warning: {e}")
        return 0

    def _run_defaulters_tribunals():
        if stype not in ("party", "company") or (len(clean_q) < 2 and len(clean_cin) < 5):
            return 0, False
        try:
            try:
                from api.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
            except ImportError:
                from services.defaulter_tribunal_service import screen_defaulters_and_tribunals
            res = screen_defaulters_and_tribunals(name=clean_q or "", cin=clean_cin or None, threshold=0.78, limit=15)
            return int(res.get("total", 0) or 0), bool(res.get("defaulter_count", 0) > 0)
        except Exception as e:
            print(f"[PublicPreview] Defaulters/Tribunals search warning: {e}")
        return 0, False

    # Fast 10-min cache for aggregate preview counts (zero PII cached)
    preview_cache_key = generate_cache_key("pub_preview", {
        "t": stype, "q": clean_q.lower(), "cin": clean_cin,
        "st": norm_state or "", "ct": norm_court, "sc": norm_scope,
        "cat": norm_category, "case_t": norm_case_type, "cn": norm_court_name,
        "yr": norm_year or "", "pt": req.party_type or "",
    })
    cached_counts = get_cached_result(preview_cache_key)
    if cached_counts and isinstance(cached_counts, dict):
        court_total = cached_counts["courts"]
        aml_total = cached_counts["aml_pep"]
        mca_total = cached_counts["mca"]
        dt_total = cached_counts.get("defaulters_tribunals", 0)
        grand_total = cached_counts["total"]
        risk_level = cached_counts["risk_level"]
    else:
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_courts = pool.submit(_run_courts)
            f_aml = pool.submit(_run_aml)
            f_mca = pool.submit(_run_mca)
            f_dt = pool.submit(_run_defaulters_tribunals)
            court_total, court_crim = f_courts.result()
            aml_total, aml_high = f_aml.result()
            mca_total = f_mca.result()
            dt_total, dt_high = f_dt.result()

        grand_total = court_total + aml_total + mca_total + dt_total
        if court_crim > 0 or aml_high or dt_high:
            risk_level = "HIGH"
        elif grand_total > 0:
            risk_level = "MODERATE"
        else:
            risk_level = "LOW"
        set_cached_result(preview_cache_key, {
            "courts": court_total, "aml_pep": aml_total, "mca": mca_total,
            "defaulters_tribunals": dt_total,
            "total": grand_total, "risk_level": risk_level,
        }, ttl_seconds=600)

    type_labels = {
        "party": "Party Name Verification",
        "case": "Case Number Verification",
        "cnr": "CNR Number Verification",
        "company": "Company / Entity Verification",
    }

    preview_token = _secrets.token_urlsafe(24)
    from datetime import datetime as _dt
    search_id = f"SRCH-{_dt.utcnow().strftime('%Y%m%d')}-{_secrets.token_hex(3).upper()}"
    now = time.time()
    with _PREVIEW_LOCK:
        # Evict expired entries
        if len(_PREVIEW_STORE) > 800:
            expired = [k for k, v in _PREVIEW_STORE.items() if now - v["created_at"] > _PREVIEW_TTL]
            for k in expired:
                _PREVIEW_STORE.pop(k, None)
        _PREVIEW_STORE[preview_token] = {
            "created_at": now,
            "search_id": search_id,
            "payload": {
                "search_type": stype,
                "query": clean_q,
                "party_type": req.party_type or "",
                "state": norm_state or "",
                "district": norm_dist or "",
                "court_type": norm_court,
                "year_filing": norm_year or "",
                "cin": clean_cin,
            },
            "counts": {
                "courts": court_total,
                "aml_pep": aml_total,
                "mca": mca_total,
                "defaulters_tribunals": dt_total,
                "total": grand_total,
            },
            "risk_level": risk_level,
        }

    # STRICT ZERO-DATA-LEAK RESPONSE: aggregate counts + risk band + opaque token ONLY
    return {
        "success": True,
        "locked": True,
        "preview_token": preview_token,
        "search_id": search_id,
        "search_type": stype,
        "search_type_label": type_labels[stype],
        "counts": {
            "courts": court_total,
            "aml_pep": aml_total,
            "mca": mca_total,
            "defaulters_tribunals": dt_total,
            "total": grand_total,
        },
        "risk_level": risk_level,
        "price_inr": _get_pricing_config()["report_price_inr"],
    }


@app.get("/api/preview/{preview_token}")
def get_authenticated_preview(
    preview_token: str,
    current_user: str = Depends(get_current_user),
):
    """
    Authenticated handoff endpoint: once the user logs in or signs up,
    retrieves their queued landing-page search parameters so /index.html
    can pre-fill and execute their real search inside the workspace.
    """
    now = time.time()
    with _PREVIEW_LOCK:
        entry = _PREVIEW_STORE.get(preview_token)
    if not entry or (now - entry["created_at"] > _PREVIEW_TTL):
        raise HTTPException(status_code=404, detail="Preview session expired or not found.")
    return {
        "success": True,
        "payload": entry["payload"],
        "counts": entry["counts"],
        "risk_level": entry["risk_level"],
    }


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
    try:
        from api.auth import decode_access_token
    except ImportError:
        from auth import decode_access_token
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
        try:
            from api.services.pg_pool import get_pg_conn
            from api.crypto import encrypt_pii, blind_index
        except ImportError:
            from services.pg_pool import get_pg_conn
            from crypto import encrypt_pii, blind_index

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


def _list_paid_reports_for_email(email: str, page: int = 1, page_size: int = 10) -> dict:
    email_clean = (email or "").strip().lower()
    page = max(1, int(page))
    page_size = max(1, min(50, int(page_size)))
    offset = (page - 1) * page_size

    try:
        try:
            from api.services.pg_pool import get_pg_conn
            from api.crypto import blind_index
        except ImportError:
            from services.pg_pool import get_pg_conn
            from crypto import blind_index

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
        try:
            from api.services.pg_pool import get_pg_conn
            from api.crypto import blind_index
        except ImportError:
            from services.pg_pool import get_pg_conn
            from crypto import blind_index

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


class PayPerSearchSendOtpRequest(BaseModel):
    email: str
    phone: str


class PayPerSearchVerifyOtpRequest(BaseModel):
    email: str
    phone: str
    otp: str


@app.post("/api/pay-per-search/send-otp")
def pps_send_otp(req: PayPerSearchSendOtpRequest, request: Request):
    """Sends a 6-digit OTP to Email and SMS (when configured in .env) for Pay-Per-Search landing page users."""
    _check_auth_rate_limit(request, "pps_send_otp", max_hits=5, window_sec=60.0)
    try:
        from api.auth import generate_otp, send_otp_email_and_sms
    except ImportError:
        from auth import generate_otp, send_otp_email_and_sms

    email_clean = (req.email or "").strip().lower()
    phone_digits = "".join(ch for ch in (req.phone or "") if ch.isdigit())

    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_clean):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if len(phone_digits) < 10 or len(phone_digits) > 15:
        raise HTTPException(status_code=400, detail="Please enter a valid 10-digit mobile number.")

    phone_norm = phone_digits[-10:]

    # Enforce uniqueness across Professional/Enterprise accounts and Pay-Per-Search Email <-> Mobile binding
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, role FROM users WHERE LOWER(email) = LOWER(?);", (email_clean,))
        pro_user = cur.fetchone()
        if pro_user:
            raise HTTPException(
                status_code=409,
                detail="This email is already registered as a Professional / Enterprise account. Please use 'Professional / Enterprise User? Log In Here' to sign in.",
            )

        cur.execute("SELECT email, phone FROM pps_users WHERE LOWER(email) = LOWER(?);", (email_clean,))
        pps_by_email = cur.fetchone()
        if pps_by_email and str(pps_by_email["phone"] or "")[-10:] != phone_norm:
            raise HTTPException(
                status_code=409,
                detail="This email or mobile number is already registered with another account. Please use your registered email and mobile number together.",
            )

        cur.execute("SELECT email, phone FROM pps_users WHERE phone = ?;", (phone_norm,))
        pps_by_phone = cur.fetchone()
        if pps_by_phone and str(pps_by_phone["email"] or "").strip().lower() != email_clean:
            raise HTTPException(
                status_code=409,
                detail="This email or mobile number is already registered with another account. Please use your registered email and mobile number together.",
            )
    finally:
        conn.close()

    otp = generate_otp()
    _store_otp(f"pps:{email_clean}", otp, ttl=300)
    _PPS_OTP_META[email_clean] = {"phone": phone_norm, "expires": time.time() + 300}

    delivery = send_otp_email_and_sms(email_clean, phone_digits, otp)
    if delivery.get("email_sent") and delivery.get("sms_sent"):
        msg = "OTP sent to your email and mobile number."
    elif delivery.get("sms_sent"):
        msg = "OTP sent to your mobile number."
    elif delivery.get("email_sent"):
        msg = "OTP sent to your email address."
    else:
        msg = "OTP generated (check email or server console in dev mode)."

    return {
        "status": "success",
        "email": email_clean,
        "phone": phone_digits,
        "email_sent": delivery.get("email_sent", False),
        "sms_sent": delivery.get("sms_sent", False),
        "message": msg,
    }


@app.post("/api/pay-per-search/verify-otp")
def pps_verify_otp(req: PayPerSearchVerifyOtpRequest, request: Request):
    """Verifies Pay-Per-Search OTP and issues a scoped JWT for landing page payments & My Reports."""
    _check_auth_rate_limit(request, "pps_verify_otp", max_hits=6, window_sec=60.0)
    try:
        from api.auth import create_access_token
    except ImportError:
        from auth import create_access_token
    from datetime import timedelta as _td

    email_clean = (req.email or "").strip().lower()
    phone_digits = "".join(ch for ch in (req.phone or "") if ch.isdigit())
    otp_clean = (req.otp or "").strip()

    stored_otp = _get_otp(f"pps:{email_clean}")
    if not stored_otp:
        raise HTTPException(status_code=400, detail="OTP has expired or was not requested. Please request a new OTP.")
    if not _hmac.compare_digest(str(stored_otp), otp_clean):
        raise HTTPException(status_code=400, detail="Incorrect OTP. Please check and try again.")

    meta = _PPS_OTP_META.pop(email_clean, None) or {}
    verified_phone = (phone_digits[-10:] if len(phone_digits) >= 10 else "") or meta.get("phone", "")
    _delete_otp(f"pps:{email_clean}")

    # Persist verified Pay-Per-Search Email <-> Mobile binding
    if verified_phone:
        conn = get_sqlite_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO pps_users (email, phone, last_login_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(email) DO UPDATE SET last_login_at = CURRENT_TIMESTAMP;
                """,
                (email_clean, verified_phone),
            )
            conn.commit()
        except Exception as e:
            print(f"[PPSUsers] Persist warning: {e}")
        finally:
            conn.close()

    token = create_access_token(
        data={
            "sub": email_clean,
            "phone": verified_phone,
            "role": "pay_per_search",
            "scope": "pay_per_search",
        },
        expires_delta=_td(hours=24),
    )

    try:
        try:
            from api.services.security_logger import log_security_event
        except ImportError:
            from services.security_logger import log_security_event
        log_security_event("pps_otp_verified", "INFO", actor=email_clean, detail=f"phone_tail={verified_phone[-4:]}")
    except Exception:
        pass

    return {
        "status": "success",
        "access_token": token,
        "token_type": "bearer",
        "email": email_clean,
        "phone": verified_phone,
    }


@app.get("/api/pay-per-search/me")
def pps_me(pps_user: dict = Depends(get_pps_user)):
    return {"authenticated": True, "email": pps_user["email"], "phone": pps_user["phone"]}


@app.get("/api/pay-per-search/my-reports")
def pps_my_reports(page: int = 1, page_size: int = 10, pps_user: dict = Depends(get_pps_user)):
    """Returns paginated list of paid verification reports belonging ONLY to the OTP-verified user."""
    res = _list_paid_reports_for_email(pps_user["email"], page=page, page_size=page_size)
    return {"success": True, "email": pps_user["email"], **res}


@app.get("/api/pay-per-search/reports/{report_id}")
def pps_get_report(report_id: str, pps_user: dict = Depends(get_pps_user)):
    """Returns a single paid verification report if owned by the OTP-verified user."""
    rep = _get_paid_report_for_email(report_id, pps_user["email"])
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found or does not belong to your account.")
    return {"success": True, "report": rep}


@app.get("/api/pay-per-search/reports/{report_id}/pdf")
def pps_download_report_pdf(report_id: str, pps_user: dict = Depends(get_pps_user)):
    """Generates and streams a certified PDF for a paid Pay-Per-Search report."""
    rep = _get_paid_report_for_email(report_id, pps_user["email"])
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found or does not belong to your account.")

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    except ImportError:
        raise HTTPException(status_code=500, detail="PDF generator (reportlab) is not installed.")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("WDTitle", parent=styles["Heading1"], fontSize=16, textColor=colors.HexColor("#1e3a8a"), spaceAfter=4)
    sub_style = ParagraphStyle("WDSub", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#475569"), spaceAfter=10)
    h2_style = ParagraphStyle("WDH2", parent=styles["Heading2"], fontSize=12, textColor=colors.HexColor("#0f172a"), spaceBefore=12, spaceAfter=6)
    cell_style = ParagraphStyle("WDCell", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#1e293b"))

    story = []
    story.append(Paragraph("WATCH DOG AI — Certified Legal &amp; Litigation Verification Report", title_style))
    story.append(Paragraph(
        f"Report ID: <b>{rep['report_id']}</b> &nbsp;|&nbsp; Search ID: <b>{rep.get('search_id') or 'N/A'}</b> &nbsp;|&nbsp; Payment ID: <b>{rep.get('payment_id') or 'Verified'}</b> &nbsp;|&nbsp; Generated: {str(rep.get('created_at') or '')[:19].replace('T', ' ')} UTC",
        sub_style,
    ))
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#cbd5e1")))
    story.append(Spacer(1, 10))

    summary_data = [
        ["Searched Subject", str(rep.get("query_name") or "N/A"), "Search Type", str(rep.get("search_type") or "party").upper()],
        ["Total Cases Found", str(rep.get("cases_count", 0)), "Risk Rating", str(rep.get("risk_level") or "LOW").upper()],
        ["Verified Account", pps_user["email"], "Payment Status", "PAID & VERIFIED"],
    ]
    summary_tbl = Table(summary_data, colWidths=[105, 165, 95, 155])
    summary_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f1f5f9")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#f1f5f9")),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(summary_tbl)
    story.append(Paragraph("Matched Litigation &amp; Registry Records", h2_style))

    records = rep.get("records") or []
    if not records:
        story.append(Paragraph("No adverse court litigation records were matched for this query across screened registries.", styles["Normal"]))
    else:
        rows = [["#", "Party / Subject", "CNR / Case No", "Type", "Court / Location", "Filing / Status"]]
        for idx, rec in enumerate(records[:100], start=1):
            party = str(rec.get("party_name") or rec.get("name") or rec.get("petitioner") or "N/A")[:80]
            cnr = str(rec.get("cnr") or rec.get("case_number") or "N/A")[:30]
            ctype = str(rec.get("case_type") or ("CRIMINAL" if rec.get("is_criminal") else "CIVIL"))[:20]
            court = " / ".join(x for x in [str(rec.get("court_name") or ""), str(rec.get("district_name") or ""), str(rec.get("state_name") or "")] if x) or "Indian Court"
            status_str = f"{rec.get('registration_date') or 'N/A'} | {rec.get('case_status') or rec.get('status') or 'Recorded'}"
            rows.append([
                str(idx),
                Paragraph(party, cell_style),
                Paragraph(cnr, cell_style),
                Paragraph(ctype, cell_style),
                Paragraph(court[:90], cell_style),
                Paragraph(status_str[:60], cell_style),
            ])
        rec_tbl = Table(rows, colWidths=[22, 130, 95, 58, 125, 90], repeatRows=1)
        rec_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 8),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(rec_tbl)

    story.append(Spacer(1, 14))
    story.append(Paragraph(
        "This certified report was generated by Watch Dog AI (watchdogai.in) from official eCourts, MCA, and Global AML/PEP registries.",
        sub_style,
    ))
    doc.build(story)
    buf.seek(0)
    safe_rid = re.sub(r"[^A-Za-z0-9_-]", "", rep["report_id"]) or "WatchDogAI_Report"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_rid}.pdf"'},
    )


def _persist_payment_order_pg(order_id: str, preview_token: str, email: str, phone: str, amount_paise: int, status: str, payment_id: Optional[str] = None):
    """SEC-011 & SEC-013: Persists payment orders to PostgreSQL with AES-256-GCM encrypted buyer PII."""
    global _PAYMENT_TABLE_READY
    try:
        try:
            from api.services.pg_pool import get_pg_conn
            from api.crypto import encrypt_pii, blind_index
        except ImportError:
            from services.pg_pool import get_pg_conn
            from crypto import encrypt_pii, blind_index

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


class CreatePaymentOrderRequest(BaseModel):
    preview_token: str
    email: Optional[str] = ""
    phone: Optional[str] = ""
    disclaimer_accepted: bool = False


class VerifyPaymentRequest(BaseModel):
    preview_token: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@app.post("/api/payments/create-order")
def create_razorpay_order(
    req: CreatePaymentOrderRequest,
    request: Request,
    pps_user: dict = Depends(get_pps_user),
):
    """
    Creates a server-side Razorpay Order (amount strictly enforced server-side from REPORT_PRICE_INR).
    Requires OTP-verified Pay-Per-Search session (pps_user).
    Returns 503 with code PAYMENT_GATEWAY_NOT_CONFIGURED if keys are not yet populated in .env.
    """
    client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    _check_public_preview_rate_limit(client_ip)

    email_clean = pps_user["email"]
    phone_clean = (pps_user.get("phone") or req.phone or "").strip()[:20]
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_clean):
        raise HTTPException(status_code=400, detail="Please verify a valid email address via OTP first.")
    if not req.disclaimer_accepted:
        raise HTTPException(
            status_code=400,
            detail="You must accept the Legal Disclaimer & User Responsibility notice before proceeding to payment.",
        )

    try:
        try:
            from api.services.security_logger import log_security_event
        except ImportError:
            from services.security_logger import log_security_event
        log_security_event(
            "payment_disclaimer_accepted",
            "INFO",
            actor=email_clean,
            detail=f"ip={client_ip} preview={req.preview_token[:12]}",
        )
    except Exception:
        pass

    now = time.time()
    with _PREVIEW_LOCK:
        entry = _PREVIEW_STORE.get(req.preview_token)
    if not entry or (now - entry["created_at"] > _PREVIEW_TTL):
        raise HTTPException(status_code=404, detail="Verification preview expired. Please run the search again.")

    rzp_key = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    price_inr = int(os.getenv("REPORT_PRICE_INR", "299") or "299")
    amount_paise = max(100, price_inr * 100)

    if not rzp_key or not rzp_secret:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "PAYMENT_GATEWAY_NOT_CONFIGURED",
                "message": "Razorpay checkout is ready — add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to .env and restart the server to accept payments."
            }
        )

    import httpx as _httpx
    receipt_id = f"wdai_{_secrets.token_hex(6)}"
    try:
        r = _httpx.post(
            "https://api.razorpay.com/v1/orders",
            auth=(rzp_key, rzp_secret),
            json={
                "amount": amount_paise,
                "currency": "INR",
                "receipt": receipt_id,
                "notes": {
                    "preview_token": req.preview_token,
                    "buyer_email": email_clean,
                    "buyer_phone": phone_clean,
                    "search_type": entry["payload"].get("search_type", "party"),
                },
            },
            timeout=12.0,
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail=f"Payment gateway error: {r.text[:200]}")
        order_data = r.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Unable to reach Razorpay API: {e}")

    order_id = order_data.get("id")
    with _PREVIEW_LOCK:
        _PAYMENT_ORDERS[order_id] = {
            "preview_token": req.preview_token,
            "email": email_clean,
            "phone": phone_clean,
            "amount_paise": amount_paise,
            "status": "created",
            "created_at": now,
        }
    _persist_payment_order_pg(order_id, req.preview_token, email_clean, phone_clean, amount_paise, "created")

    return {
        "success": True,
        "key_id": rzp_key,
        "order_id": order_id,
        "amount": amount_paise,
        "currency": "INR",
        "buyer_email": email_clean,
        "buyer_phone": phone_clean,
    }


@app.post("/api/payments/verify")
def verify_razorpay_payment(
    req: VerifyPaymentRequest,
    pps_user: dict = Depends(get_pps_user),
):
    """
    Cryptographically verifies Razorpay HMAC-SHA256 payment signature server-side.
    Requires OTP-verified Pay-Per-Search session matching the order's buyer email.
    Only after verification succeeds are the full report records fetched, persisted to My Reports, and returned.
    """
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not rzp_secret:
        raise HTTPException(status_code=503, detail="Payment gateway secret not configured.")

    expected_sig = _hmac.new(
        rzp_secret.encode("utf-8"),
        f"{req.razorpay_order_id}|{req.razorpay_payment_id}".encode("utf-8"),
        _hashlib.sha256,
    ).hexdigest()

    if not _hmac.compare_digest(expected_sig, (req.razorpay_signature or "").strip()):
        raise HTTPException(status_code=400, detail="Payment signature verification failed.")

    with _PREVIEW_LOCK:
        order = _PAYMENT_ORDERS.get(req.razorpay_order_id)
        entry = _PREVIEW_STORE.get(req.preview_token)
        if not order or order.get("preview_token") != req.preview_token or not entry:
            raise HTTPException(status_code=404, detail="Order or preview session not found.")
        if order.get("email") != pps_user["email"]:
            raise HTTPException(status_code=403, detail="Payment order does not match your verified session.")
        order["status"] = "paid"
        order["payment_id"] = req.razorpay_payment_id
        order["paid_at"] = time.time()
    _persist_payment_order_pg(
        req.razorpay_order_id, req.preview_token, order["email"],
        order.get("phone", ""), order["amount_paise"], "paid", req.razorpay_payment_id
    )
    try:
        try:
            from api.services.security_logger import log_security_event
        except ImportError:
            from services.security_logger import log_security_event
        log_security_event("payment_verified", "INFO", actor=order["email"], detail=f"order={req.razorpay_order_id} payment={req.razorpay_payment_id}")
    except Exception:
        pass

    # Fetch full unlocked court records for the verified paid search
    p = entry["payload"]
    court_req = SearchRequest(
        name=p.get("query") or "" if p.get("search_type") != "cnr" else "",
        cnr=(p.get("query") or "").upper() if p.get("search_type") == "cnr" else None,
        state=p.get("state") or None,
        district=p.get("district") or None,
        registration_date=p.get("year_filing") or None,
        court_type=p.get("court_type") or "all",
        page=1,
        size=50,
        petitioner=(p.get("party_type") == "petitioner"),
        respondent=(p.get("party_type") == "respondent"),
    )
    records = []
    try:
        res = search_records(
            req=court_req,
            background_tasks=BackgroundTasks(),
            current_user=order["email"],
            log_query_type="paid_report_unlock",
        )
        if isinstance(res, dict):
            records = res.get("results") or []
    except Exception as e:
        print(f"[PaymentVerify] Court fetch warning: {e}")

    query_name = p.get("query") or p.get("cin") or "Subject"
    search_type = p.get("search_type") or "party"

    # Also include RBI Credit / Wilful Defaulters & Tribunal (NGT) hits in the paid report
    dt_has_defaulter = False
    try:
        try:
            from api.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
        except ImportError:
            from services.defaulter_tribunal_service import screen_defaulters_and_tribunals
        dt_res = screen_defaulters_and_tribunals(name=query_name, cin=p.get("cin") or None, threshold=0.78, limit=20)
        for d in (dt_res.get("defaulters") or []):
            dt_has_defaulter = True
            records.append({
                "party_name": d.get("borrower_name") or query_name,
                "cnr": d.get("borrower_pan") or d.get("director_din") or d.get("reporting_cycle") or "RBI-DEFAULTER",
                "case_type": d.get("category_label") or "RBI Wilful Defaulter",
                "court_name": d.get("bank_name") or "RBI / Bank Registry",
                "district_name": d.get("branch_name") or "",
                "state_name": d.get("state") or "",
                "registration_date": d.get("reporting_cycle") or "N/A",
                "case_status": f"Outstanding: {d.get('outstanding_display', '—')}",
                "similarity": d.get("similarity_pct", 90.0),
                "is_criminal": True,
            })
        for t in (dt_res.get("tribunals") or []):
            records.append({
                "party_name": t.get("party_name") or query_name,
                "cnr": t.get("case_number") or t.get("diary_number") or "NGT",
                "case_type": t.get("tribunal_name") or "National Green Tribunal",
                "court_name": t.get("zonal_bench") or "NGT Bench",
                "district_name": t.get("location") or "",
                "state_name": "",
                "registration_date": t.get("filing_date") or "N/A",
                "case_status": t.get("case_status") or "Pending",
                "similarity": t.get("similarity_pct", 90.0),
                "is_criminal": False,
            })
    except Exception as e:
        print(f"[PaymentVerify] Defaulter/Tribunal fetch warning: {e}")

    has_crim = dt_has_defaulter or any(r.get("is_criminal") or _is_criminal_record_py(r) for r in records)
    risk_level = "HIGH" if has_crim else ("MODERATE" if len(records) >= 3 else (entry.get("risk_level") or "LOW"))

    saved_report = _save_paid_report(
        order_id=req.razorpay_order_id,
        payment_id=req.razorpay_payment_id,
        email=order["email"],
        phone=order.get("phone", ""),
        query_name=query_name,
        search_type=search_type,
        risk_level=risk_level,
        counts=entry.get("counts") or {},
        records=records,
        search_id=entry.get("search_id"),
    )

    return {
        "success": True,
        "verified": True,
        "report_id": saved_report["report_id"],
        "search_id": saved_report["search_id"],
        "created_at": saved_report["created_at"],
        "risk_level": saved_report["risk_level"],
        "search_type": search_type,
        "payment_id": req.razorpay_payment_id,
        "order_id": req.razorpay_order_id,
        "query_name": query_name,
        "records": records,
        "counts": entry["counts"],
    }


@app.get("/api/pricing")
def get_public_pricing():
    """Returns public plan pricing and quotas configured via .env."""
    cfg = _get_pricing_config()
    return {
        "success": True,
        **cfg,
        "plans": {
            "pay_per_search": {
                "id": "pay_per_search",
                "name": "Pay Per Search",
                "price_inr": cfg["report_price_inr"],
                "billing": "one_time",
            },
            "professional": {
                "id": "professional",
                "name": "Professional",
                "price_inr": cfg["pro_price_inr"],
                "monthly_quota": cfg["pro_monthly_quota"],
                "duration_days": cfg["plan_duration_days"],
                "billing": "monthly_pass",
            },
            "enterprise": {
                "id": "enterprise",
                "name": "Enterprise",
                "price_inr": cfg["enterprise_price_inr"],
                "monthly_quota": cfg["enterprise_monthly_quota"],
                "duration_days": cfg["plan_duration_days"],
                "billing": "monthly_pass" if cfg["enterprise_price_inr"] > 0 else "custom",
            },
        },
    }


class SupportInquiryRequest(BaseModel):
    name: str
    email: str
    phone: Optional[str] = None
    topic: Optional[str] = "general"  # "enterprise" | "support" | "billing" | "general"
    message: str


@app.post("/api/public/support-inquiry")
def submit_public_support_inquiry(req: SupportInquiryRequest, request: Request):
    """
    Captures Enterprise demo requests or Support tickets from the landing page guided assistant.
    Stores cleanly in SQLite (support_inquiries) and logs a security/audit event.
    """
    client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    _check_public_preview_rate_limit(client_ip)

    name = (req.name or "").strip()[:120]
    email = (req.email or "").strip().lower()[:160]
    phone = (req.phone or "").strip()[:24]
    topic = (req.topic or "general").strip().lower()[:40]
    message = (req.message or "").strip()[:1500]

    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Please enter your name.")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if len(message) < 5:
        raise HTTPException(status_code=400, detail="Please include a short message so our team can help.")

    ticket_id = f"WD-{_secrets.token_hex(3).upper()}"
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO support_inquiries (ticket_id, name, email, phone, topic, message, client_ip, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'open');
            """,
            (ticket_id, name, email, phone or None, topic, message, client_ip),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        try:
            from api.services.security_logger import log_security_event
        except ImportError:
            from services.security_logger import log_security_event
        log_security_event("support_inquiry_created", "INFO", actor=email, detail=f"ticket={ticket_id} topic={topic} ip={client_ip}")
    except Exception:
        pass

    return {
        "success": True,
        "ticket_id": ticket_id,
        "message": f"Thank you, {name}! Ticket {ticket_id} has been logged. Our team will reach out to {email} shortly.",
    }


class CreatePlanOrderRequest(BaseModel):
    plan: str  # "professional" | "enterprise"


class VerifyPlanPaymentRequest(BaseModel):
    plan: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@app.post("/api/payments/plan/create-order")
def create_plan_razorpay_order(
    req: CreatePlanOrderRequest,
    current_user: str = Depends(get_current_user),
):
    """
    Creates a server-side Razorpay Order for upgrading a logged-in Free Trial account
    to Professional or Enterprise (amount strictly enforced server-side from .env).
    """
    plan = (req.plan or "").strip().lower()
    if plan not in ("professional", "enterprise"):
        raise HTTPException(status_code=400, detail="Invalid plan selected. Choose 'professional' or 'enterprise'.")

    cfg = _get_pricing_config()
    price_inr = cfg["pro_price_inr"] if plan == "professional" else cfg["enterprise_price_inr"]
    if price_inr <= 0:
        raise HTTPException(
            status_code=400,
            detail="Enterprise pricing is set to Custom. Please contact sales@watchdog.ai or your account administrator."
        )

    rzp_key = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not rzp_key or not rzp_secret:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "PAYMENT_GATEWAY_NOT_CONFIGURED",
                "message": "Razorpay checkout is ready — add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to .env and restart the server to accept payments."
            }
        )

    amount_paise = max(100, int(price_inr) * 100)
    duration_days = cfg["plan_duration_days"]

    buyer_name = current_user.split("@")[0]
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT full_name FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        urow = cur.fetchone()
        if urow and urow["full_name"]:
            buyer_name = urow["full_name"]
    finally:
        conn.close()

    import httpx as _httpx
    receipt_id = f"wdai_{plan[:3]}_{_secrets.token_hex(5)}"
    try:
        r = _httpx.post(
            "https://api.razorpay.com/v1/orders",
            auth=(rzp_key, rzp_secret),
            json={
                "amount": amount_paise,
                "currency": "INR",
                "receipt": receipt_id,
                "notes": {
                    "order_type": "plan_upgrade",
                    "plan_tier": plan,
                    "user_email": current_user,
                    "duration_days": str(duration_days),
                },
            },
            timeout=12.0,
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail=f"Payment gateway error: {r.text[:200]}")
        order_data = r.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Unable to reach Razorpay API: {e}")

    order_id = order_data.get("id")
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT OR REPLACE INTO plan_payment_orders
                (order_id, user_email, plan_tier, amount_paise, currency, duration_days, status)
            VALUES (?, ?, ?, ?, 'INR', ?, 'created');
            """,
            (order_id, current_user.strip().lower(), plan, amount_paise, duration_days),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "success": True,
        "key_id": rzp_key,
        "order_id": order_id,
        "amount": amount_paise,
        "price_inr": price_inr,
        "currency": "INR",
        "plan": plan,
        "duration_days": duration_days,
        "buyer_email": current_user,
        "buyer_name": buyer_name,
    }


def _set_auth_cookie(response, token: str, request: Optional[Request] = None):
    """Sets JWT access_token in an HttpOnly, SameSite=Lax cookie (Secure in prod/HTTPS)."""
    try:
        from api.auth import ACCESS_TOKEN_EXPIRE_MINUTES
    except ImportError:
        from auth import ACCESS_TOKEN_EXPIRE_MINUTES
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


@app.post("/api/auth/logout")
def logout():
    """Clears the HttpOnly access_token cookie cleanly."""
    resp = _JSONResponse(content={"success": True, "message": "Logged out successfully."})
    resp.delete_cookie(key="access_token", path="/", samesite="lax")
    return resp


@app.post("/api/payments/plan/verify")
def verify_plan_razorpay_payment(
    req: VerifyPlanPaymentRequest,
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """
    Verifies Razorpay HMAC-SHA256 payment signature for a Professional/Enterprise upgrade
    and immediately activates the user's plan and monthly quota.
    """
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not rzp_secret:
        raise HTTPException(status_code=503, detail="Payment gateway secret not configured.")

    expected_sig = _hmac.new(
        rzp_secret.encode("utf-8"),
        f"{req.razorpay_order_id}|{req.razorpay_payment_id}".encode("utf-8"),
        _hashlib.sha256,
    ).hexdigest()
    if not _hmac.compare_digest(expected_sig, (req.razorpay_signature or "").strip()):
        raise HTTPException(status_code=400, detail="Payment signature verification failed.")

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT order_id, user_email, plan_tier, amount_paise, duration_days, status FROM plan_payment_orders WHERE order_id = ?;",
            (req.razorpay_order_id,),
        )
        order = cur.fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Plan upgrade order not found.")
        if (order["user_email"] or "").lower() != current_user.strip().lower():
            raise HTTPException(status_code=403, detail="Payment order does not belong to your account.")

        already_paid = (order["status"] == "paid")
        if not already_paid:
            cur.execute(
                "UPDATE plan_payment_orders SET status = 'paid', payment_id = ?, paid_at = CURRENT_TIMESTAMP WHERE order_id = ?;",
                (req.razorpay_payment_id, req.razorpay_order_id),
            )
            conn.commit()
        plan_tier = order["plan_tier"]
        duration_days = order["duration_days"]
    finally:
        conn.close()

    activated = _activate_user_plan(current_user, plan_tier, duration_days=duration_days)
    try:
        try:
            from api.services.security_logger import log_security_event
        except ImportError:
            from services.security_logger import log_security_event
        log_security_event(
            "plan_payment_verified",
            "INFO",
            actor=current_user,
            detail=f"plan={plan_tier} order={req.razorpay_order_id} payment={req.razorpay_payment_id}",
        )
    except Exception:
        pass

    try:
        from api.auth import create_access_token
    except ImportError:
        from auth import create_access_token
    new_token = create_access_token(data={
        "sub": activated["email"],
        "name": activated["full_name"],
        "role": activated["role"],
        "tenant_id": activated["tenant_id"],
        "organization_name": activated["organization_name"],
        "subscription_status": activated["subscription_status"],
        "plan_tier": activated["plan_tier"],
    })

    resp = _JSONResponse(content={
        "success": True,
        "verified": True,
        "plan_tier": activated["plan_tier"],
        "subscription_status": activated["subscription_status"],
        "subscription_expires_at": activated["subscription_expires_at"],
        "monthly_search_quota": activated["monthly_search_quota"],
    })
    _set_auth_cookie(resp, new_token, request)
    return resp


@app.post("/api/payments/webhook")
async def razorpay_webhook(request: Request):
    """Server-to-server Razorpay webhook with HMAC-SHA256 signature validation."""
    webhook_secret = (os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip()
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Webhook secret not configured.")
    raw_body = await request.body()
    received_sig = (request.headers.get("X-Razorpay-Signature") or "").strip()
    expected_sig = _hmac.new(webhook_secret.encode("utf-8"), raw_body, _hashlib.sha256).hexdigest()
    if not _hmac.compare_digest(expected_sig, received_sig):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")
    try:
        event = json.loads(raw_body.decode("utf-8"))
        if event.get("event") in ("payment.captured", "order.paid"):
            pay_entity = (event.get("payload") or {}).get("payment", {}).get("entity", {})
            oid = pay_entity.get("order_id")
            pid = pay_entity.get("id")
            if oid:
                with _PREVIEW_LOCK:
                    if oid in _PAYMENT_ORDERS:
                        _PAYMENT_ORDERS[oid]["status"] = "paid"
                        _PAYMENT_ORDERS[oid]["payment_id"] = pid
                # Also check if this order is a Professional / Enterprise plan upgrade
                conn = get_sqlite_conn()
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT user_email, plan_tier, duration_days, status FROM plan_payment_orders WHERE order_id = ?;",
                        (oid,),
                    )
                    p_order = cur.fetchone()
                    if p_order and p_order["status"] != "paid":
                        cur.execute(
                            "UPDATE plan_payment_orders SET status = 'paid', payment_id = ?, paid_at = CURRENT_TIMESTAMP WHERE order_id = ?;",
                            (pid, oid),
                        )
                        conn.commit()
                        _activate_user_plan(p_order["user_email"], p_order["plan_tier"], duration_days=p_order["duration_days"])
                finally:
                    conn.close()
    except Exception:
        pass
    return {"status": "ok"}


# ──────────────────────────────────────────────────────────────────────────────
# Partner REST API v1 & Developer Key Endpoints
# ──────────────────────────────────────────────────────────────────────────────

class PartnerSearchRequest(BaseModel):
    name: Optional[str] = None
    cnr: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    court_type: Optional[str] = "all"
    registration_date: Optional[str] = None
    threshold: Optional[float] = 0.75
    petitioner: Optional[bool] = False
    respondent: Optional[bool] = False
    page: int = 1
    page_size: int = 20

class CreateApiKeyRequest(BaseModel):
    key_name: str
    organization_name: Optional[str] = None
    rate_limit_per_min: Optional[int] = 60

@app.post(
    "/api/v1/partner/search",
    tags=["Partner REST API v1"],
    summary="Search 7.9M+ Court & Live Verified Records",
    description="Unified legal search across all High Courts, District Courts, and Supreme Court with live verification. Authenticate with 'X-API-Key: bls_live_...' or 'Authorization: Bearer bls_live_...'."
)
def partner_search(
    req: PartnerSearchRequest,
    background_tasks: BackgroundTasks,
    client: dict = Depends(get_api_key_client)
):
    if (not req.name or len(req.name.strip()) < 2) and (not req.cnr or len(req.cnr.strip()) < 5):
        raise HTTPException(
            status_code=400,
            detail="Must provide at least a 'name' (2+ characters) or a 'cnr' (5+ characters)."
        )

    search_req = SearchRequest(
        name=req.name or "",
        cnr=req.cnr,
        state=req.state,
        district=req.district,
        registration_date=req.registration_date,
        court_type=req.court_type,
        page=req.page,
        size=req.page_size,
        petitioner=req.petitioner,
        respondent=req.respondent,
        threshold=req.threshold
    )

    res = search_records(
        req=search_req,
        background_tasks=background_tasks,
        current_user=client.get("user_email", "partner_api"),
        log_query_type="partner_api_search"
    )

    if isinstance(res, dict):
        res["partner"] = {
            "organization": client.get("organization_name"),
            "key_name": client.get("key_name"),
            "monthly_quota": client.get("monthly_quota"),
            "used_count": client.get("used_count")
        }
    return res

@app.get(
    "/api/v1/partner/case/{cnr}",
    tags=["Partner REST API v1"],
    summary="Get Case Docket & Hearing History by CNR",
    description="Retrieve comprehensive 39-field case dossier, hearing history, advocates, judges, and orders for a CNR. Authenticate with 'X-API-Key: bls_live_...'."
)
def partner_case_report(
    cnr: str,
    refresh: bool = False,
    client: dict = Depends(get_api_key_client)
):
    clean_cnr = (cnr or "").strip().upper()
    if not clean_cnr or len(clean_cnr) < 5:
        raise HTTPException(status_code=400, detail="Invalid CNR format")

    res = get_case_report_endpoint(
        cnr=clean_cnr,
        refresh=refresh,
        current_user=client.get("user_email", "partner_api")
    )
    if isinstance(res, dict):
        res["partner"] = {
            "organization": client.get("organization_name"),
            "key_name": client.get("key_name")
        }
    return res

# ── Developer Key Management Endpoints (Dashboard / UI) ──
@app.post(
    "/api/v1/developer/keys",
    tags=["Developer Portal"],
    summary="Generate a New Partner API Key",
    description="Creates a new 'bls_live_...' secret API key. The secret key is only displayed once upon creation."
)
def create_developer_key(
    req: CreateApiKeyRequest,
    current_user: str = Depends(get_current_user)
):
    if not req.key_name or len(req.key_name.strip()) < 2:
        raise HTTPException(status_code=400, detail="key_name is required (2+ chars)")

    org_name = req.organization_name
    if not org_name:
        try:
            conn = get_sqlite_conn()
            cur = conn.cursor()
            cur.execute("SELECT organization_name FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
            row = cur.fetchone()
            if row and row["organization_name"]:
                org_name = row["organization_name"]
            conn.close()
        except Exception:
            pass

    key_res = generate_api_key(
        user_email=current_user,
        key_name=req.key_name.strip(),
        organization_name=org_name or "Default Organization",
        rate_limit_per_min=req.rate_limit_per_min or 60
    )
    return {"success": True, "data": key_res}

@app.get(
    "/api/v1/developer/keys",
    tags=["Developer Portal"],
    summary="List Partner API Keys",
    description="Lists active and revoked keys for the authenticated user/organization (never exposes raw secret hashes)."
)
def get_developer_keys(
    current_user: str = Depends(get_current_user)
):
    keys = list_api_keys(current_user)
    return {"success": True, "data": keys}

@app.delete(
    "/api/v1/developer/keys/{key_id}",
    tags=["Developer Portal"],
    summary="Revoke an API Key",
    description="Deactivates a partner API key so it can no longer be used."
)
def delete_developer_key(
    key_id: int,
    current_user: str = Depends(get_current_user)
):
    revoked = revoke_api_key(current_user, key_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="API Key not found or does not belong to your account")
    return {"success": True, "message": "API Key revoked successfully"}


@app.post("/suggest")
def suggest_names(req: SuggestRequest, current_user: str = Depends(get_current_user)):
    if not req.name or len(req.name.strip()) < 2:
        return {"success": True, "data": []}
        
    try:
        target_field = req.field if req.field in ["party_name", "state_name", "district_name"] else "party_name"
        
        # We suggest from the main court_records index primarily
        suggest_index = "court_records"
        
        if target_field == "party_name":
            response = es.search(
                index=suggest_index,
                ignore_unavailable=True,
                query={
                    "match": {
                        "party_name.ngram": {
                            "query": req.name,
                            "operator": "and"
                        }
                    }
                },
                size=15,
                source=["party_name"]
            )
            suggestions = list(set([hit["_source"]["party_name"] for hit in response["hits"]["hits"]]))
        else:
            response = es.search(
                index=suggest_index,
                ignore_unavailable=True,
                query={
                    "match": {
                        target_field: {
                            "query": req.name,
                            "operator": "and"
                        }
                    }
                },
                size=0,
                aggs={
                    "unique_values": {
                        "terms": {
                            "field": f"{target_field}.keyword" if target_field in ["state_name", "district_name"] else target_field,
                            "size": 10
                        }
                    }
                }
            )
            suggestions = [bucket["key"] for bucket in response["aggregations"]["unique_values"]["buckets"]]
            
        return {"success": True, "data": suggestions[:8]}
    except Exception as e:
        if "ConnectionError" in str(type(e)) or "Connection error" in str(e) or "10061" in str(e):
            pass
        else:
            print(f"Suggest Error: {e}")
        fallback_res = _proxy_to_live_api("/suggest", req.model_dump(), current_user)
        if fallback_res is not None:
            return fallback_res
        return {"success": True, "data": []}


# ─────────────────────────────────────────────────────────────
#  BATCH NAME SCREENER  —  NEW ENDPOINTS
# ─────────────────────────────────────────────────────────────




class ScreenerRequest(BaseModel):
    court_type: str = "all"
    threshold: float = 0.90


@app.post("/upload-screener")
async def upload_screener(
    file: UploadFile = File(...),
    court_type: str = Form("all"),
    threshold: float = Form(0.90),
    current_user: str = Depends(get_current_user)
):
    """
    Dynamic Excel parser + Elasticsearch name matching.
    - Uses identical ES phonetic search as Interactive Search for parity.
    - Supports court_type: all | district | high | supreme
    """
    # SEC-007: Require paid/admin user + enforce strict file extension & 5MB size limit
    _require_paid_user(current_user)
    fname_lower = (file.filename or "").lower()
    if not fname_lower.endswith((".xlsx", ".xls", ".csv")):
        raise HTTPException(status_code=400, detail="Unsupported file format. Please upload an .xlsx, .xls, or .csv file.")

    try:
        import openpyxl
    except ImportError:
        raise HTTPException(status_code=500, detail="openpyxl not installed. Run: pip install openpyxl")

    MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Uploaded file exceeds the 5 MB maximum size limit.")

    NAME_ALIASES = [
        "name", "party name", "entity name", "company name", "borrower name",
        "customer name", "client name", "vendor name", "contractor name",
        "counterparty name", "applicant name", "petitioner name", "respondent name",
        "litigant name", "accused name", "defendant name", "director name",
        "obligor name", "debtor name", "guarantor name", "individual name",
        "firm name", "organization name", "account name", "subject name", "target name",
        "borrower", "customer", "client", "vendor", "contractor",
        "counterparty", "applicant", "petitioner", "respondent", "litigant",
        "accused", "defendant", "director", "obligor", "debtor",
        "guarantor", "individual", "entity", "company", "party", "firm"
    ]
    PAN_ALIASES      = ["pan no", "pan number", "pan_no", "pancard", "tax id", "id number", "cin", "pan"]
    ADDRESS_ALIASES  = ["address", "registered address", "residence", "addr", "location", "city"]
    REGION_ALIASES   = ["region", "zone", "area", "branch", "territory"]
    STATE_ALIASES    = ["state", "state name", "state_name", "province"]
    DISTRICT_ALIASES = ["district", "district name", "district_name"]
    FATHER_ALIASES   = ["father name", "fathers name", "father s name", "husband name", "spouse name", "guardian name", "relative name", "s o", "w o", "father"]
    AGE_ALIASES      = ["age", "years", "age yrs", "candidate age"]
    PIN_ALIASES      = ["pin code", "pincode", "pin", "postal code", "zip", "police station", "locality"]
    SL_ALIASES       = ["sl no", "s.no", "sno", "sr no", "serial no", "sr", "serial", "sl", "id", "#"]

    def _clean_header_cell(c: str) -> str:
        return re.sub(r'[^A-Z0-9]', ' ', str(c or '').upper()).strip()

    def find_col(headers_cleaned: list, aliases: list) -> Optional[int]:
        for alias in aliases:
            a_clean = _clean_header_cell(alias)
            for i, h in enumerate(headers_cleaned):
                if not h:
                    continue
                if a_clean == h or a_clean in h or h in a_clean:
                    return i
        return None

    try:
        filename_lower = (file.filename or "").lower()
        raw_rows = []

        if filename_lower.endswith(".csv"):
            import csv
            text_stream = io.StringIO(content.decode("utf-8", errors="replace"))
            reader = csv.reader(text_stream)
            raw_rows = [list(r) for r in reader if any(str(c).strip() for c in r)]
        else:
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.active
            for row in ws.iter_rows(values_only=True):
                if any(c is not None and str(c).strip() for c in row):
                    raw_rows.append(list(row))
            wb.close()

        if not raw_rows:
            raise HTTPException(status_code=400, detail="Uploaded file is empty or contains no data.")

        header_idx = None
        name_col = None
        pan_col = None
        addr_col = None
        reg_col = None
        state_col = None
        dist_col = None
        father_col = None
        age_col = None
        pin_col = None
        sl_col = None
        raw_headers = []

        # Search top 15 rows for the true table header (skips decorative titles / blank rows)
        for r_idx, row in enumerate(raw_rows[:15]):
            non_empty = [c for c in row if c is not None and str(c).strip()]
            if len(non_empty) <= 1 and (r_idx + 1 < len(raw_rows)) and len([c for c in raw_rows[r_idx + 1] if c is not None and str(c).strip()]) > 1:
                continue
            row_headers_cleaned = [_clean_header_cell(c) for c in row]
            found_name = find_col(row_headers_cleaned, NAME_ALIASES)
            if found_name is not None:
                header_idx = r_idx
                name_col = found_name
                raw_headers = [str(c).strip() if c is not None else "" for c in row]
                pan_col = find_col(row_headers_cleaned, PAN_ALIASES)
                addr_col = find_col(row_headers_cleaned, ADDRESS_ALIASES)
                reg_col = find_col(row_headers_cleaned, REGION_ALIASES)
                state_col = find_col(row_headers_cleaned, STATE_ALIASES)
                dist_col = find_col(row_headers_cleaned, DISTRICT_ALIASES)
                father_col = find_col(row_headers_cleaned, FATHER_ALIASES)
                age_col = find_col(row_headers_cleaned, AGE_ALIASES)
                pin_col = find_col(row_headers_cleaned, PIN_ALIASES)
                sl_col = find_col(row_headers_cleaned, SL_ALIASES)
                break

        # Fallback if no explicit header matched: check first column with textual names
        if name_col is None:
            row_0 = raw_rows[0]
            raw_headers = [str(c).strip() if c is not None else f"Column {i+1}" for i, c in enumerate(row_0)]
            for col_cand in range(len(row_0)):
                samples = [str(raw_rows[r][col_cand]).strip() for r in range(min(5, len(raw_rows))) if col_cand < len(raw_rows[r])]
                if any(len(s) > 2 and not s.isdigit() for s in samples):
                    name_col = col_cand
                    header_idx = 0
                    break
            if name_col is None:
                name_col = 0
                header_idx = 0

        entities = []
        for row in raw_rows[header_idx + 1:]:
            if not row or all(c is None or str(c).strip() == "" for c in row):
                continue
            raw_name = row[name_col] if name_col < len(row) else None
            name = str(raw_name).strip() if raw_name is not None else ""
            if not name or name.lower() in ("none", "nan", "n/a", "-", "null", "nil", ""):
                continue

            def safe_get(col):
                if col is None or col >= len(row): return ""
                v = row[col]
                return str(v).strip() if v is not None and str(v).lower() not in ("none", "nan", "n/a", "null") else ""

            addr_val = safe_get(addr_col)
            state_val = safe_get(state_col)
            dist_val = safe_get(dist_col)
            father_val = safe_get(father_col)
            pin_val = safe_get(pin_col)
            age_str = safe_get(age_col)
            age_int = None
            if age_str:
                m_age = re.search(r'\b(\d{2,3})\b', age_str)
                if m_age:
                    parsed_a = int(m_age.group(1))
                    if 18 <= parsed_a <= 110:
                        age_int = parsed_a

            # Auto-extract state & 6-digit pin from address if dedicated columns are absent
            if not pin_val and addr_val:
                m_pin = re.search(r'\b([1-9]\d{5})\b', addr_val)
                if m_pin:
                    pin_val = m_pin.group(1)
            if not state_val and addr_val:
                addr_low = addr_val.lower()
                for st_name in _ALL_INDIAN_STATES_LIST:
                    if st_name.lower() in addr_low:
                        state_val = st_name
                        break

            entities.append({
                "sl_no":       safe_get(sl_col) or str(len(entities) + 1),
                "name":        name,
                "pan":         safe_get(pan_col),
                "address":     addr_val,
                "region":      safe_get(reg_col),
                "state":       state_val,
                "district":    dist_val,
                "father_name": father_val,
                "age":         age_int,
                "pin_code":    pin_val,
            })

        detected_columns = {
            "name":    raw_headers[name_col] if name_col is not None and name_col < len(raw_headers) else f"Column {name_col+1}",
            "pan":     raw_headers[pan_col]  if pan_col  is not None and pan_col < len(raw_headers)  else None,
            "address": raw_headers[addr_col] if addr_col is not None and addr_col < len(raw_headers) else None,
            "region":  raw_headers[reg_col]  if reg_col  is not None and reg_col < len(raw_headers)  else None,
            "sl_no":   raw_headers[sl_col]   if sl_col   is not None and sl_col < len(raw_headers)   else None,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse file: {e}")

    if not entities:
        raise HTTPException(status_code=400, detail="No valid entity names found in uploaded file.")

    # ── ES Matching ──
    target_index = INDEX_PATTERN
    if court_type == "district":
        target_index = "court_records"
    elif court_type == "high":
        target_index = "high_court_records"
    elif court_type == "supreme":
        target_index = "supreme_court_records"

    results = []
    
    # Process queries (using sequential for stability)
    overall_has_criminal = False
    for entity in entities:
        name = entity["name"]
        
        # Call Interactive Search internally with optional disambiguation clues (silent background matching)
        req = SearchRequest(
            name=name,
            state=entity.get("state") or None,
            district=entity.get("district") or None,
            court_type=court_type,
            page=1,
            size=50,
            threshold=threshold,
            father_name=entity.get("father_name") or None,
            age=entity.get("age"),
            location_hint=entity.get("pin_code") or None,
        )
        search_res = search_records(req, current_user=current_user, log_query_type=None)
        
        matches = []
        max_entity_sim = 0.0
        state_name = None
        has_criminal = False
        has_pending_crim = False
        
        if search_res.get("success") and search_res.get("data"):
            for rec in search_res["data"]:
                confidence = rec.get("confidence", 0)
                if confidence > max_entity_sim:
                    max_entity_sim = confidence
                    state_name = rec.get("state_name")
                if confidence >= (threshold * 100):
                    is_crim = _is_criminal_record_py(rec)
                    if is_crim:
                        has_criminal = True
                        overall_has_criminal = True
                        rec_status = str(rec.get("case_status") or rec.get("status") or "").lower()
                        if any(term in rec_status for term in ("pending", "active", "hearing", "stage", "trial", "pre-trial")):
                            has_pending_crim = True
                    matches.append({
                        "id":                rec.get("cnr") or rec.get("diary_number") or str(rec.get("id")),
                        "cnr":               rec.get("cnr") or rec.get("diary_number") or "",
                        "party_name":        rec.get("party_name", ""),
                        "case_type":         rec.get("case_type") or rec.get("caseType") or ("Criminal Case" if is_crim else "Civil Proceeding"),
                        "acts_sections":     rec.get("acts_sections") or [],
                        "is_criminal":       is_crim,
                        "registration_date": str(rec.get("registration_date") or rec.get("date_of_registration") or ""),
                        "state_name":        rec.get("state_name", ""),
                        "district_name":     rec.get("district_name", ""),
                        "court_name":        rec.get("court_name", ""),
                        "source_index":      rec.get("source_index", ""),
                        "similarity":        confidence,
                        "disposal_is_final": rec.get("disposal_is_final", False),
                        "disposal_nature":   rec.get("disposal_nature", ""),
                        "case_number":       rec.get("case_number", ""),
                    })
        
        # Risk assessment: High Risk if at least 1 criminal case found; Low Risk otherwise
        entity_risk = "high" if has_criminal else "low"
        entity_status = ("pending" if has_pending_crim else "disposed") if has_criminal else "clear"
            
        # Log this specific query under screener_query
        log_query(current_user, "screener_query", state_name, entity_risk, search_query=name, details=f"Batch File: {file.filename}, Row {entity['sl_no']}", case_status=entity_status)
        
        results.append({
            "sl_no":        entity["sl_no"],
            "query_name":   name,
            "pan":          entity["pan"],
            "address":      entity["address"],
            "region":       entity["region"],
            "match_count":  len(matches),
            "matches":      matches,
            "has_criminal": has_criminal,
            "risk_level":   entity_risk
        })
        
    # Log the complete batch upload summary (High Risk if any criminal case found in batch, else Low Risk)
    overall_risk = "high" if overall_has_criminal else "low"
    overall_status = "pending" if overall_has_criminal else "clear"
    log_query(current_user, "screener_upload", None, overall_risk, case_status=overall_status)

    return {
        "success":          True,
        "file_name":        file.filename,
        "total_entities":   len(entities),
        "total_matched":    sum(1 for r in results if r["match_count"] > 0),
        "results":          results,
        "court_type":       court_type,
        "threshold_pct":    round(threshold * 100, 1),
        "detected_columns": detected_columns,
        "overall_risk":     overall_risk
    }


class ReportRequest(BaseModel):
    query_name: str
    pan:        Optional[str] = ""
    address:    Optional[str] = ""
    region:     Optional[str] = ""
    matches:    List[dict]    = []


class CompleteReportRequest(BaseModel):
    results: List[ReportRequest]


@app.post("/download-screener-report")
def download_screener_report(req: ReportRequest, current_user: str = Depends(get_current_user)):
    """Generate and stream a styled .xlsx report for a single screened entity."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=500, detail="openpyxl not installed")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Screening Report"

    # ── Colour palette ──
    DARK_BG    = "0F121D"
    PURPLE     = "7C3AED"
    GREEN      = "059669"
    ORANGE     = "D97706"
    WHITE      = "FFFFFF"
    LIGHT_GREY = "1E2235"
    MID_GREY   = "374151"

    def cell_style(cell, bold=False, fg=WHITE, bg=None, size=11, align="left", wrap=False):
        cell.font      = Font(name="Calibri", bold=bold, color=fg, size=size)
        cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if bg:
            cell.fill = PatternFill("solid", fgColor=bg)

    thin = Side(style="thin", color="374151")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ── Title banner ──
    ws.merge_cells("A1:H1")
    ws["A1"] = "WATCH DOG AI — Name Screening Verification Report"
    cell_style(ws["A1"], bold=True, fg=WHITE, bg=PURPLE, size=14, align="center")
    ws.row_dimensions[1].height = 32

    # ── Entity info block ──
    has_crim = any(m.get("is_criminal") or _is_criminal_record_py(m) for m in req.matches)
    info_rows = [
        ("Searched Name", req.query_name),
        ("PAN Number",    req.pan or "N/A"),
        ("Address",       req.address or "N/A"),
        ("Region",        req.region or "N/A"),
        ("Total Matches", str(len(req.matches))),
        ("Risk Profile",  "HIGH RISK (Criminal Proceeding Identified)" if has_crim else "LOW RISK (Civil Only / No Criminal Cases)")
    ]
    for i, (label, value) in enumerate(info_rows, start=2):
        ws[f"A{i}"] = label
        ws[f"B{i}"] = value
        cell_style(ws[f"A{i}"], bold=True, fg="A78BFA", bg=LIGHT_GREY)
        val_fg = "F87171" if label == "Risk Profile" and has_crim else ("34D399" if label == "Risk Profile" else WHITE)
        cell_style(ws[f"B{i}"], bold=(label == "Risk Profile"), fg=val_fg, bg=DARK_BG)
        ws.merge_cells(f"B{i}:I{i}")
    ws.row_dimensions[8].height = 4  # spacer

    # ── Match table header ──
    header_row = 9
    headers = ["#", "Party Name (DB)", "CNR", "Case Type", "Similarity %",
               "Registration Date", "State", "District", "Court Name"]
    col_widths = [4, 38, 22, 16, 14, 18, 16, 18, 22]

    for col_idx, (h, w) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=h)
        cell_style(cell, bold=True, fg=WHITE, bg=MID_GREY, align="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(col_idx)].width = w
    ws.row_dimensions[header_row].height = 22

    # ── Match rows ──
    for r_idx, match in enumerate(req.matches, start=1):
        row = header_row + r_idx
        sim = match.get("similarity", 0)
        sim_color = GREEN if sim >= 95 else (ORANGE if sim >= 90 else "DC2626")
        row_bg = DARK_BG if r_idx % 2 == 0 else LIGHT_GREY

        cType = "District Court"
        if match.get("source_index") == "high_court_records":
            cType = "High Court"
        elif match.get("source_index") == "supreme_court_records":
            cType = "Supreme Court"

        is_crim_row = match.get("is_criminal") or _is_criminal_record_py(match)
        case_type_val = match.get("case_type") or ("CRIMINAL" if is_crim_row else "CIVIL")

        values = [
            r_idx,
            match.get("party_name", ""),
            match.get("cnr", ""),
            case_type_val,
            f"{sim}%",
            match.get("registration_date", ""),
            match.get("state_name", ""),
            match.get("district_name", ""),
            cType,
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col_idx, value=val)
            fg = "F87171" if col_idx == 4 and is_crim_row else (sim_color if col_idx == 5 else WHITE)
            cell_style(cell, fg=fg, bg=row_bg, align="center" if col_idx in (1, 4, 5, 6) else "left", wrap=(col_idx == 2))
            cell.border = border
        ws.row_dimensions[row].height = 18

    # ── Stream the workbook ──
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    safe_name = req.query_name.replace(" ", "_")[:40]
    filename  = f"{safe_name}_Screening_Report.xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@app.post("/download-complete-screener-report")
def download_complete_screener_report(req: CompleteReportRequest, current_user: str = Depends(get_current_user)):
    """Generate and stream a styled .xlsx report for ALL screened entities in the batch."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=500, detail="openpyxl not installed")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Complete Batch Summary"

    DARK_BG    = "0F121D"
    PURPLE     = "7C3AED"
    GREEN      = "059669"
    ORANGE     = "D97706"
    WHITE      = "FFFFFF"
    LIGHT_GREY = "1E2235"
    MID_GREY   = "374151"

    def cell_style(cell, bold=False, fg=WHITE, bg=None, size=11, align="left", wrap=False):
        cell.font      = Font(name="Calibri", bold=bold, color=fg, size=size)
        cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if bg:
            cell.fill = PatternFill("solid", fgColor=bg)

    thin = Side(style="thin", color="374151")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells("A1:J1")
    ws["A1"] = "WATCH DOG AI — Complete Batch Screening Summary"
    cell_style(ws["A1"], bold=True, fg=WHITE, bg=PURPLE, size=14, align="center")
    ws.row_dimensions[1].height = 32

    header_row = 3
    headers = ["#", "Searched Name", "Party Name (DB)", "CNR", "Case Type", "Similarity %",
               "Registration Date", "State", "District", "Court Name"]
    col_widths = [5, 28, 38, 22, 16, 14, 18, 16, 18, 22]

    for col_idx, (h, w) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=h)
        cell_style(cell, bold=True, fg=WHITE, bg=MID_GREY, align="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(col_idx)].width = w
    ws.row_dimensions[header_row].height = 22

    current_row = header_row + 1
    
    for r_idx, entity in enumerate(req.results, start=1):
        row_bg = DARK_BG if r_idx % 2 == 0 else LIGHT_GREY
        searched_name = entity.query_name
        
        if not entity.matches:
            # Add a single row indicating No Match
            values = [
                r_idx, searched_name, "No Match Found", "—", "—", "—", "—", "—", "—", "—"
            ]
            for col_idx, val in enumerate(values, start=1):
                cell = ws.cell(row=current_row, column=col_idx, value=val)
                cell_style(cell, fg=WHITE, bg=row_bg, align="center" if col_idx in (1, 5, 6) else "left", wrap=True)
                cell.border = border
            ws.row_dimensions[current_row].height = 18
            current_row += 1
        else:
            # Add a row for each match
            for m_idx, match in enumerate(entity.matches):
                sim = match.get("similarity", 0)
                sim_color = GREEN if sim >= 95 else (ORANGE if sim >= 90 else "DC2626")
                
                cType = "District Court"
                if match.get("source_index") == "high_court_records":
                    cType = "High Court"
                elif match.get("source_index") == "supreme_court_records":
                    cType = "Supreme Court"

                is_crim_row = match.get("is_criminal") or _is_criminal_record_py(match)
                case_type_val = match.get("case_type") or ("CRIMINAL" if is_crim_row else "CIVIL")

                values = [
                    r_idx if m_idx == 0 else "",  # Only show index on first match
                    searched_name if m_idx == 0 else "", # Only show searched name on first match
                    match.get("party_name", ""),
                    match.get("cnr", ""),
                    case_type_val,
                    f"{sim}%",
                    match.get("registration_date", ""),
                    match.get("state_name", ""),
                    match.get("district_name", ""),
                    cType,
                ]
                for col_idx, val in enumerate(values, start=1):
                    cell = ws.cell(row=current_row, column=col_idx, value=val)
                    fg = "F87171" if col_idx == 5 and is_crim_row else (sim_color if col_idx == 6 else WHITE)
                    cell_style(cell, fg=fg, bg=row_bg, align="center" if col_idx in (1, 5, 6) else "left", wrap=(col_idx in (2, 3)))
                    cell.border = border
                ws.row_dimensions[current_row].height = 18
                current_row += 1

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = "Complete_Batch_Screener_Report.xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
@app.get("/cache-stats")
def get_cache_stats(current_user: str = Depends(get_current_super_admin)):
    """Super Admin endpoint to visually check Redis cache status."""
    try:
        try:
            from api.cache import redis_client
        except ImportError:
            from cache import redis_client
            
        if not redis_client:
            return {"status": "error", "message": "Redis is not connected."}
        
        keys = redis_client.keys("search:*")
        return {
            "status": "online",
            "total_cached_searches": len(keys),
            "sample_keys": [k.decode('utf-8') if isinstance(k, bytes) else k for k in keys[:10]]
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.get("/clear-cache")
def clear_cache(current_user: str = Depends(get_current_super_admin)):
    """Super Admin endpoint to clear all search cache from Redis."""
    try:
        try:
            from api.cache import redis_client
        except ImportError:
            from cache import redis_client
            
        if not redis_client:
            return {"status": "error", "message": "Redis is not connected."}
        
        keys = redis_client.keys("search:*")
        if keys:
            redis_client.delete(*keys)
        return {"status": "success", "message": f"Cleared {len(keys)} cached search queries."}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.get("/cache-dump")
def cache_dump(current_user: str = Depends(get_current_super_admin)):
    """Super Admin diagnostic endpoint (disabled in production)."""
    if os.getenv("NODE_ENV", "development").strip().lower() in ("production", "prod"):
        raise HTTPException(status_code=403, detail="Cache dump is disabled in production.")
    try:
        try:
            from api.cache import redis_client
        except ImportError:
            from cache import redis_client
            
        if not redis_client:
            return {"status": "error", "message": "Redis is not connected."}
        
        keys = redis_client.keys("search:*")
        dump = {}
        for k in keys:
            key_str = k.decode('utf-8') if isinstance(k, bytes) else k
            val = redis_client.get(k)
            try:
                dump[key_str] = json.loads(val)
            except Exception:
                dump[key_str] = val
                
        return {
            "total_cached": len(keys),
            "cache_contents": dump
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ─────────────────────────────────────────────────────────────
#  AUTHENTICATION ENDPOINTS
# ─────────────────────────────────────────────────────────────

@app.get("/legal_bg.png")
def get_background_image():
    bg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "legal_bg.png")
    if not os.path.exists(bg_path):
        raise HTTPException(status_code=404, detail="Background image not found")
    return FileResponse(bg_path, media_type="image/png")

@app.get("/dashboard_bg.png")
def get_dashboard_background_image():
    bg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_bg.png")
    if not os.path.exists(bg_path):
        raise HTTPException(status_code=404, detail="Dashboard background image not found")
    return FileResponse(bg_path, media_type="image/png")

_AUTH_RATE_HITS: Dict[str, List[float]] = {}

def _check_auth_rate_limit(request: Request, bucket: str, max_hits: int, window_sec: float = 60.0):
    """SEC-006: Per-IP sliding-window brute-force limiter for authentication endpoints."""
    client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    key = f"{bucket}:{client_ip}"
    now = time.time()
    with _PREVIEW_LOCK:
        hits = [t for t in _AUTH_RATE_HITS.get(key, []) if now - t < window_sec]
        if len(hits) >= max_hits:
            try:
                try:
                    from api.services.security_logger import log_security_event
                except ImportError:
                    from services.security_logger import log_security_event
                log_security_event("auth_rate_limited", "WARNING", ip=client_ip, detail=f"bucket={bucket} exceeded {max_hits}/{int(window_sec)}s")
            except Exception:
                pass
            raise HTTPException(status_code=429, detail="Too many authentication attempts. Please wait a minute and try again.")
        hits.append(now)
        _AUTH_RATE_HITS[key] = hits


@app.post("/api/auth/signup")
def signup(req: UserSignup, request: Request):
    _check_auth_rate_limit(request, "signup", max_hits=6, window_sec=60.0)
    if not req.password or len(req.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters long.")
    try:
        from api.auth import hash_password, generate_otp, send_otp_email
    except ImportError:
        from auth import hash_password, generate_otp, send_otp_email
        
    email = req.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address format.")
        
    # Domain extraction
    domain = email.split("@")[-1]
    
    # Validation based on signup_type
    signup_type = req.signup_type
    org_name = req.org_name
    
    # Exclude public email domains for organization signups
    public_domains = {
        "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", 
        "live.com", "icloud.com", "aol.com", "zoho.com", "mail.com", "yandex.com", "rediffmail.com"
    }
    
    if signup_type in ("org_create", "org_join"):
        if domain in public_domains:
            raise HTTPException(
                status_code=400, 
                detail=f"Public email domains (like {domain}) cannot be used to register an organization. Please use a work email."
            )
            
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="An account with this email already exists.")
        cur.execute("SELECT id FROM pps_users WHERE LOWER(email) = LOWER(?);", (email,))
        if cur.fetchone():
            raise HTTPException(status_code=409, detail="This email is already registered as a Pay-Per-Search account. Please sign in via OTP on the landing page or use a different work email.")
            
        role = "individual"
        tenant_id = None
        organization_name = None
        organization_domain = None
        
        if signup_type == "org_create":
            if not org_name or not org_name.strip():
                raise HTTPException(status_code=400, detail="Organization Name is required to create an organization.")
            
            # Check if domain is already registered
            cur.execute("SELECT id FROM users WHERE organization_domain = ? LIMIT 1;", (domain,))
            if cur.fetchone():
                raise HTTPException(status_code=400, detail=f"An organization with the domain '{domain}' is already registered.")
            
            import uuid
            # Generate a unique 8-character tenant ID
            tenant_id = f"org_{uuid.uuid4().hex[:8]}"
            role = "org_admin"
            organization_name = org_name.strip()
            organization_domain = domain
            
        elif signup_type == "org_join":
            # Search for the org_admin of this domain to map tenant_id and org_name
            cur.execute(
                "SELECT tenant_id, organization_name FROM users WHERE organization_domain = ? AND role = 'org_admin' LIMIT 1;",
                (domain,)
            )
            org = cur.fetchone()
            if not org:
                raise HTTPException(
                    status_code=400,
                    detail=f"No organization is registered with the email domain '{domain}'. Please ask your administrator to create it first."
                )
            tenant_id = org["tenant_id"]
            organization_name = org["organization_name"]
            organization_domain = domain
            role = "org_user"
            
        pwd_hash = hash_password(req.password)
        cur.execute(
            """
            INSERT INTO users (email, password_hash, full_name, is_approved, role, tenant_id, organization_name, organization_domain)
            VALUES (?, ?, ?, 0, ?, ?, ?, ?);
            """,
            (email, pwd_hash, req.name, role, tenant_id, organization_name, organization_domain)
        )
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}")
    finally:
        conn.close()
        
    otp = generate_otp()
    _store_otp(email, otp, ttl=60)
        
    send_otp_email(email, otp)

    # Record signup IP & location asynchronously
    record_access_event_async(
        db_path=SQLITE_DB_PATH,
        event_type="signup",
        ip_address=extract_client_ip(request),
        user_email=email,
        visitor_id=request.cookies.get("wd_vid"),
        is_authenticated=True,
        user_agent=request.headers.get("user-agent"),
        path="/api/auth/signup",
        referrer=request.headers.get("referer"),
        redis_client=_get_redis(),
        update_user_signup=True,
    )
    return {"status": "success", "message": "Verification code sent to email."}

@app.post("/api/auth/verify-otp")
def verify_otp(req: VerifyOtpRequest, request: Request):
    _check_auth_rate_limit(request, "verify_otp", max_hits=6, window_sec=60.0)
    email = req.email.strip().lower()
    otp = req.otp.strip()
    
    stored_otp = _get_otp(email)
    if not stored_otp:
        raise HTTPException(status_code=400, detail="OTP has expired or does not exist. Please request a new code.")
        
    if not _hmac.compare_digest(str(stored_otp), str(otp)):
        raise HTTPException(status_code=400, detail="Incorrect verification code. Please try again.")
        
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE users SET is_approved = 1 WHERE email = ?;", (email,))
        conn.commit()
        _delete_otp(email)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error during approval: {e}")
    finally:
        conn.close()
        
    return {"status": "success", "message": "Email verified and account activated."}

@app.post("/api/auth/resend-otp")
def resend_otp(req: ResendOtpRequest, request: Request):
    _check_auth_rate_limit(request, "resend_otp", max_hits=3, window_sec=60.0)
    try:
        from api.auth import generate_otp, send_otp_email
    except ImportError:
        from auth import generate_otp, send_otp_email
        
    email = req.email.strip().lower()
    
    conn = get_sqlite_conn()
    user_exists = False
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE email = ?;", (email,))
        user_exists = cur.fetchone() is not None
    finally:
        conn.close()
        
    # SEC-006: Uniform response prevents account/email enumeration
    if user_exists:
        otp = generate_otp()
        _store_otp(email, otp, ttl=60)
        send_otp_email(email, otp)
    return {"status": "success", "message": "If an account exists for this email, a new verification code has been sent."}

@app.post("/api/auth/login")
def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends()):
    _check_auth_rate_limit(request, "login", max_hits=10, window_sec=60.0)
    try:
        from api.auth import verify_password, create_access_token
    except ImportError:
        from auth import verify_password, create_access_token
        
    email = form_data.username.strip().lower()
    password = form_data.password
    
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT full_name, role, tenant_id, organization_name, password_hash, is_approved, subscription_status FROM users WHERE email = ?;",
            (email,)
        )
        user = cur.fetchone()
        client_ip = extract_client_ip(request)
        if not user:
            record_access_event_async(
                db_path=SQLITE_DB_PATH,
                event_type="login_failed",
                ip_address=client_ip,
                user_email=email,
                visitor_id=request.cookies.get("wd_vid"),
                is_authenticated=False,
                user_agent=request.headers.get("user-agent"),
                path="/api/auth/login",
                redis_client=_get_redis(),
            )
            raise HTTPException(status_code=400, detail="Invalid email or password.")
            
        if not verify_password(password, user["password_hash"]):
            record_access_event_async(
                db_path=SQLITE_DB_PATH,
                event_type="login_failed",
                ip_address=client_ip,
                user_email=email,
                visitor_id=request.cookies.get("wd_vid"),
                is_authenticated=False,
                user_agent=request.headers.get("user-agent"),
                path="/api/auth/login",
                redis_client=_get_redis(),
            )
            raise HTTPException(status_code=400, detail="Invalid email or password.")
            
        if not user["is_approved"]:
            raise HTTPException(status_code=403, detail="Your account registration is still pending verification.")
    finally:
        conn.close()
        
    access_token = create_access_token(data={
        "sub": email,
        "name": user["full_name"],
        "role": user["role"],
        "tenant_id": user["tenant_id"],
        "organization_name": user["organization_name"],
        "subscription_status": user["subscription_status"] or "unpurchased"
    })

    # Record successful login IP, location & check for new-country anomaly
    record_access_event_async(
        db_path=SQLITE_DB_PATH,
        event_type="login",
        ip_address=client_ip,
        user_email=email,
        visitor_id=request.cookies.get("wd_vid"),
        is_authenticated=True,
        user_agent=request.headers.get("user-agent"),
        path="/api/auth/login",
        referrer=request.headers.get("referer"),
        redis_client=_get_redis(),
        update_user_last_login=True,
        check_new_country=True,
    )
    resp = _JSONResponse(content={"access_token": access_token, "token_type": "bearer"})
    _set_auth_cookie(resp, access_token, request)
    return resp

@app.get("/api/me")
@app.get("/api/auth/me")
def get_current_user_profile(current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, email, full_name, role, tenant_id, organization_name, organization_domain,
                   subscription_status, plan_tier, subscription_expires_at, monthly_search_quota
            FROM users WHERE LOWER(email) = LOWER(?);
            """,
            (current_user,)
        )
        user = cur.fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User profile not found.")
        
        user_dict = dict(user)
        role = (user_dict.get("role") or "individual").lower()
        sub_status = user_dict.get("subscription_status")
        if not sub_status:
            sub_status = "purchased" if role in ["super_admin", "org_admin", "org_user"] else "unpurchased"
        if role != "super_admin" and _is_subscription_expired(user_dict.get("subscription_expires_at")):
            sub_status = "unpurchased"
        user_dict["subscription_status"] = sub_status

        plan_tier = (user_dict.get("plan_tier") or "").strip().lower()
        if not plan_tier:
            if role in ("super_admin", "org_admin", "org_user"):
                plan_tier = "enterprise"
            elif sub_status in ("purchased", "subscribed"):
                plan_tier = "professional"
            else:
                plan_tier = "free"
        if sub_status not in ("purchased", "subscribed") and role not in ("super_admin", "org_admin", "org_user"):
            plan_tier = "free"
        user_dict["plan_tier"] = plan_tier

        cfg = _get_pricing_config()
        quota = user_dict.get("monthly_search_quota")
        if quota is None:
            quota = cfg["pro_monthly_quota"] if plan_tier == "professional" else (0 if plan_tier == "enterprise" else 0)
        used = _get_monthly_search_usage(current_user)
        user_dict["monthly_search_quota"] = int(quota or 0)
        user_dict["monthly_searches_used"] = used
        user_dict["monthly_searches_remaining"] = max(0, int(quota) - used) if (quota and int(quota) > 0) else None

        return {"success": True, "user": user_dict}
    finally:
        conn.close()

class LogEventRequest(BaseModel):
    report_name: Optional[str] = None
    search_query: Optional[str] = None
    details: Optional[str] = None
    risk_level: Optional[str] = "low"
    search_id: Optional[str] = None
    report_id: Optional[str] = None

@app.post("/api/stats/log_report")
def log_report(request: Request, req: Optional[LogEventRequest] = None, current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT tenant_id FROM users WHERE email = ?;", (current_user,))
        user_row = cur.fetchone()
        tenant_id = user_row["tenant_id"] if user_row else None
        
        rep_name = req.report_name if req else None
        q_term = req.search_query if req else None
        d_str = req.details if req else "SaaS Report Export"
        r_lvl = (req.risk_level if req and req.risk_level in ["high", "medium", "low"] else "low")
        s_id = (req.search_id if req and req.search_id else None)
        r_id = (req.report_id if req and req.report_id else generate_report_id())
        client_ip = extract_client_ip(request)
        geo = resolve_ip_location(client_ip, db_path=SQLITE_DB_PATH, redis_client=_get_redis(), allow_network=False)
        loc_label = format_location_label(geo)

        cur.execute(
            """
            INSERT INTO query_logs (user_email, tenant_id, query_type, risk_level, search_query, details, ip_address, location_label, search_id, report_id) 
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (current_user, tenant_id, "report_generated", r_lvl, q_term or rep_name, d_str, client_ip, loc_label, s_id, r_id)
        )
        conn.commit()
        return {"success": True, "report_id": r_id, "search_id": s_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@app.post("/api/stats/log_download")
def log_download(request: Request, req: Optional[LogEventRequest] = None, current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT tenant_id FROM users WHERE email = ?;", (current_user,))
        user_row = cur.fetchone()
        tenant_id = user_row["tenant_id"] if user_row else None

        rep_name = req.report_name if req else None
        q_term = req.search_query if req else None
        d_str = req.details if req else "SaaS PDF/Excel Download"
        s_id = (req.search_id if req and req.search_id else None)
        r_id = (req.report_id if req and req.report_id else generate_report_id())
        client_ip = extract_client_ip(request)
        geo = resolve_ip_location(client_ip, db_path=SQLITE_DB_PATH, redis_client=_get_redis(), allow_network=False)
        loc_label = format_location_label(geo)

        cur.execute(
            """
            INSERT INTO query_logs (user_email, tenant_id, query_type, search_query, details, ip_address, location_label, search_id, report_id) 
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (current_user, tenant_id, "report_downloaded", q_term or rep_name, d_str, client_ip, loc_label, s_id, r_id)
        )
        conn.commit()
        return {"success": True, "report_id": r_id, "search_id": s_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@app.get("/api/stats/audit_logs")
def get_audit_logs(
    metric_type: Optional[str] = "all",
    scope: Optional[str] = "user",
    query: Optional[str] = None,
    limit: int = 200,
    offset: int = 0,
    current_user: str = Depends(get_current_user)
):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        
        # Check current user role and tenant safely
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        user_row = cur.fetchone()
            
        user_role = (user_row["role"] if user_row and user_row["role"] else "individual").lower()
        user_tenant = user_row["tenant_id"] if user_row else None
        
        where_clauses = []
        params = []
        
        # Scope Enforcement
        if scope == "admin":
            if user_role != "super_admin":
                raise HTTPException(status_code=403, detail="Super Admin permission required for platform audit logs.")
        elif scope == "org":
            if user_role not in ["org_admin", "super_admin"]:
                raise HTTPException(status_code=403, detail="Org Admin permission required for organization audit logs.")
            where_clauses.append("(q.tenant_id = ? OR u.tenant_id = ?)")
            params.extend([user_tenant, user_tenant])
        else: # "user"
            where_clauses.append("LOWER(q.user_email) = LOWER(?)")
            params.append(current_user)
            
        # Metric Type Filtering
        if metric_type == "searches":
            where_clauses.append("q.query_type IN ('interactive_search', 'screener_query')")
        elif metric_type == "reports":
            where_clauses.append("q.query_type IN ('report_generated', 'screener_upload')")
        elif metric_type == "risk":
            where_clauses.append("q.risk_level = 'high'")
        elif metric_type == "downloads":
            where_clauses.append("q.query_type = 'report_downloaded'")
        elif metric_type == "api":
            where_clauses.append("q.query_type = 'partner_api_search'")

        # Text Query Filtering (search by name, email, query term, details, state)
        if query and query.strip():
            q_clean = f"%{query.strip().lower()}%"
            where_clauses.append("""
                (LOWER(q.user_email) LIKE ? OR 
                 LOWER(COALESCE(u.full_name, '')) LIKE ? OR 
                 LOWER(COALESCE(u.organization_name, '')) LIKE ? OR 
                 LOWER(COALESCE(q.search_query, '')) LIKE ? OR 
                 LOWER(COALESCE(q.details, '')) LIKE ? OR 
                 LOWER(COALESCE(q.state_name, '')) LIKE ?)
            """)
            params.extend([q_clean] * 6)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        
        # Total Count
        cur.execute(f"""
            SELECT COUNT(*) 
            FROM query_logs q
            LEFT JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
            {where_sql};
        """, params)
        total_count = cur.fetchone()[0]

        # Log Items Query
        cur.execute(f"""
            SELECT 
                q.id,
                q.user_email,
                q.tenant_id,
                q.query_type,
                q.state_name,
                q.risk_level,
                q.search_query,
                q.details,
                q.search_id,
                q.report_id,
                q.created_at,
                u.full_name,
                u.organization_name,
                u.organization_domain,
                u.role
            FROM query_logs q
            LEFT JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
            {where_sql}
            ORDER BY q.created_at DESC
            LIMIT ? OFFSET ?;
        """, params + [limit, offset])

        rows = cur.fetchall()
        logs = [dict(r) for r in rows]

        return {
            "success": True,
            "metric_type": metric_type,
            "scope": scope,
            "total": total_count,
            "logs": logs
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch audit logs: {e}")
    finally:
        conn.close()

def get_current_super_admin(current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "individual"
        if role != "super_admin" and current_user.lower() not in ["anandavelan50@gmail.com", "balasubramaniam.mohan@gmail.com"]:
            raise HTTPException(status_code=403, detail="Access denied. Super Admin authorization required.")
        return current_user
    finally:
        conn.close()

def get_current_admin_user(current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        row = cur.fetchone()
        role = (row["role"] if row else None) or "individual"
        if role not in ["super_admin", "org_admin"] and current_user.lower() not in ["anandavelan50@gmail.com", "balasubramaniam.mohan@gmail.com", "admin@brainlyn.com"]:
            raise HTTPException(status_code=403, detail="Access denied. Admin authorization required.")
        return current_user
    finally:
        conn.close()

@app.get("/api/me")
def get_me(current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, email, full_name, is_approved, role, tenant_id, organization_name, organization_domain, subscription_status, created_at FROM users WHERE email = ?;",
            (current_user,)
        )
        user = cur.fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User profile not found.")
        
        user_role = user["role"] or "individual"
        sub_status = user["subscription_status"] if user["subscription_status"] is not None else ("purchased" if user_role in ["super_admin", "org_admin", "org_user"] else "unpurchased")

        return {
            "success": True,
            "user": {
                "id": user["id"],
                "email": user["email"],
                "full_name": user["full_name"],
                "role": user_role,
                "tenant_id": user["tenant_id"],
                "organization_name": user["organization_name"],
                "organization_domain": user["organization_domain"],
                "subscription_status": sub_status,
                "is_approved": bool(user["is_approved"]),
                "created_at": user["created_at"]
            }
        }
    finally:
        conn.close()

@app.get("/api/stats/usage")
def get_usage_stats(
    target_user: Optional[str] = None,
    current_user: str = Depends(get_current_user)
):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        
        # Get caller details
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE email = ?;", (current_user,))
        caller_row = cur.fetchone()
        if not caller_row:
            raise HTTPException(status_code=404, detail="User not found.")
            
        caller_role = caller_row["role"] or "individual"
        caller_tenant_id = caller_row["tenant_id"]
        
        target_profile = None
        user_to_query = current_user
        is_targeted = bool(target_user and target_user.strip())

        if is_targeted:
            clean_target = target_user.strip().lower()
            if caller_role not in ["super_admin", "org_admin"] and current_user.lower() not in ["anandavelan50@gmail.com", "admin@brainlyn.com"]:
                raise HTTPException(status_code=403, detail="Permission denied to inspect other user analytics")
            
            cur.execute("""
                SELECT id, email, full_name, role, organization_name, organization_domain, tenant_id, is_approved, created_at 
                FROM users 
                WHERE LOWER(email) = ?;
            """, (clean_target,))
            t_row = cur.fetchone()
            if not t_row:
                raise HTTPException(status_code=404, detail=f"Target user '{target_user}' not found.")
            
            # If org_admin, ensure target belongs to their tenant
            if caller_role == "org_admin":
                if t_row["tenant_id"] != caller_tenant_id and (not t_row["organization_name"] or (caller_row["organization_name"] and t_row["organization_name"].lower() != caller_row["organization_name"].lower())):
                    raise HTTPException(status_code=403, detail="Permission denied to inspect users outside your organization.")
                if t_row["role"] == "super_admin":
                    raise HTTPException(status_code=403, detail="Permission denied: Org Admin cannot view Super Admin data.")
                
            user_to_query = t_row["email"]
            target_profile = {
                "id": t_row["id"],
                "email": t_row["email"],
                "full_name": t_row["full_name"] or t_row["email"].split('@')[0],
                "role": t_row["role"] or "individual",
                "organization_name": t_row["organization_name"] or "Individual Account",
                "organization_domain": t_row["organization_domain"],
                "tenant_id": t_row["tenant_id"],
                "is_approved": bool(t_row["is_approved"]),
                "created_at": t_row["created_at"]
            }
            role = t_row["role"] or "individual"
            tenant_id = t_row["tenant_id"]
            org_name = t_row["organization_name"]
            is_org = False
            is_super_admin = False
        else:
            role = caller_role
            tenant_id = caller_tenant_id
            org_name = caller_row["organization_name"]
            is_org_admin = (role == "org_admin")
            is_super_admin = (role == "super_admin")
            is_org = bool(tenant_id) and (is_org_admin or is_super_admin)
        
        # Base filter for the active target user
        user_filter = "LOWER(user_email) = LOWER(?)"
        user_param = (user_to_query,)
        
        org_filter = "tenant_id = ?"
        org_param = (tenant_id,)
        
        # Retrieve personal metrics
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query');",
            user_param
        )
        total_searches = cur.fetchone()[0]

        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type = 'partner_api_search';",
            user_param
        )
        api_queries = cur.fetchone()[0]
        
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('report_generated', 'screener_upload');",
            user_param
        )
        reports_generated = cur.fetchone()[0]
        
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type = 'report_downloaded';",
            user_param
        )
        reports_downloaded = cur.fetchone()[0]
        
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high';",
            user_param
        )
        high_risk_found = cur.fetchone()[0]

        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high' AND case_status = 'disposed';",
            user_param
        )
        high_risk_disposed = cur.fetchone()[0]
        high_risk_pending = max(0, high_risk_found - high_risk_disposed)
        
        # Organization Metrics (only for org_admin or super_admin with a tenant_id when not targeting specific individual)
        org_searches = 0
        org_api_queries = 0
        org_reports = 0
        org_downloads = 0
        org_high_risk = 0
        org_high_risk_pending = 0
        org_high_risk_disposed = 0
        member_usage = []
        
        if is_org and not is_targeted:
            if caller_role == "org_admin":
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('interactive_search', 'screener_query');""",
                    (tenant_id, (org_name or "").lower())
                )
                org_searches = cur.fetchone()[0]

                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type = 'partner_api_search';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_api_queries = cur.fetchone()[0]
                
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('report_generated', 'screener_upload');""",
                    (tenant_id, (org_name or "").lower())
                )
                org_reports = cur.fetchone()[0]
                
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type = 'report_downloaded';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_downloads = cur.fetchone()[0]
                
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('interactive_search', 'screener_query') 
                          AND q.risk_level = 'high';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_high_risk = cur.fetchone()[0]

                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('interactive_search', 'screener_query') 
                          AND q.risk_level = 'high'
                          AND q.case_status = 'disposed';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_high_risk_disposed = cur.fetchone()[0]
                org_high_risk_pending = max(0, org_high_risk - org_high_risk_disposed)
                
                cur.execute(
                    """
                    SELECT email, full_name, role, created_at 
                    FROM users 
                    WHERE (tenant_id = ? OR LOWER(organization_name) = LOWER(?)) 
                      AND role IN ('org_admin', 'org_user')
                    ORDER BY role DESC, full_name ASC;
                    """,
                    (tenant_id, (org_name or "").lower())
                )
                members = cur.fetchall()
            else:
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('interactive_search', 'screener_query');",
                    org_param
                )
                org_searches = cur.fetchone()[0]

                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type = 'partner_api_search';",
                    org_param
                )
                org_api_queries = cur.fetchone()[0]
                
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('report_generated', 'screener_upload');",
                    org_param
                )
                org_reports = cur.fetchone()[0]
                
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type = 'report_downloaded';",
                    org_param
                )
                org_downloads = cur.fetchone()[0]
                
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high';",
                    org_param
                )
                org_high_risk = cur.fetchone()[0]

                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high' AND case_status = 'disposed';",
                    org_param
                )
                org_high_risk_disposed = cur.fetchone()[0]
                org_high_risk_pending = max(0, org_high_risk - org_high_risk_disposed)
                
                cur.execute(
                    """
                    SELECT email, full_name, role, created_at 
                    FROM users 
                    WHERE tenant_id = ? 
                    ORDER BY role DESC, full_name ASC;
                    """,
                    org_param
                )
                members = cur.fetchall()
            for m in members:
                cur.execute(
                    "SELECT COUNT(*) FROM query_logs WHERE user_email = ? AND query_type IN ('interactive_search', 'screener_query');",
                    (m["email"],)
                )
                m_searches = cur.fetchone()[0]

                cur.execute(
                    "SELECT COUNT(*) FROM query_logs WHERE user_email = ? AND query_type = 'partner_api_search';",
                    (m["email"],)
                )
                m_api = cur.fetchone()[0]
                
                member_usage.append({
                    "email": m["email"],
                    "name": m["full_name"],
                    "role": m["role"] or "org_user",
                    "searches": m_searches,
                    "api_queries": m_api,
                    "joined_at": m["created_at"]
                })

        # Super Admin Platform-Wide Metrics
        system_metrics = None
        if is_super_admin and not is_targeted:
            cur.execute("SELECT COUNT(*) FROM users;")
            total_users_cnt = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(DISTINCT tenant_id) FROM users WHERE tenant_id IS NOT NULL AND tenant_id != '';")
            active_orgs_cnt = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(*) FROM users WHERE is_approved = 0;")
            pending_approvals_cnt = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type IN ('interactive_search', 'screener_query');")
            total_system_searches = cur.fetchone()[0]

            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type = 'partner_api_search';")
            total_system_api = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high';")
            total_system_high_risk = cur.fetchone()[0]

            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high' AND case_status = 'disposed';")
            total_system_high_risk_disposed = cur.fetchone()[0]
            total_system_high_risk_pending = max(0, total_system_high_risk - total_system_high_risk_disposed)

            system_metrics = {
                "total_users": total_users_cnt,
                "active_orgs": active_orgs_cnt,
                "pending_approvals": pending_approvals_cnt,
                "total_searches": total_system_searches,
                "total_api_queries": total_system_api,
                "total_system_api_queries": total_system_api,
                "total_high_risk": total_system_high_risk,
                "total_high_risk_pending": total_system_high_risk_pending,
                "total_high_risk_disposed": total_system_high_risk_disposed
            }
                
        # Time-series data for "Search Volume (30 days)"
        import datetime
        today = datetime.date.today()
        dates_list = [today - datetime.timedelta(days=i) for i in range(29, -1, -1)]
        search_volume_by_day = {d.strftime("%Y-%m-%d"): 0 for d in dates_list}
        
        cur.execute(
            f"""
            SELECT date(created_at) as log_date, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search')
            GROUP BY log_date;
            """,
            user_param
        )
        for row in cur.fetchall():
            d_str = row["log_date"]
            if d_str in search_volume_by_day:
                search_volume_by_day[d_str] = row["cnt"]
                
        # Case Type Donut
        cur.execute(
            f"""
            SELECT query_type, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search')
            GROUP BY query_type;
            """,
            user_param
        )
        case_types = {"interactive": 0, "batch": 0, "api": 0}
        for row in cur.fetchall():
            if row["query_type"] == "interactive_search":
                case_types["interactive"] = row["cnt"]
            elif row["query_type"] == "screener_query":
                case_types["batch"] = row["cnt"]
            elif row["query_type"] == "partner_api_search":
                case_types["api"] = row["cnt"]
                
        # Risk Trend
        risk_trend = {d.strftime("%Y-%m-%d"): {"high": 0, "medium": 0, "low": 0} for d in dates_list}
        cur.execute(
            f"""
            SELECT date(created_at) as log_date, risk_level, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search')
            GROUP BY log_date, risk_level;
            """,
            user_param
        )
        for row in cur.fetchall():
            d_str = row["log_date"]
            r_lvl = row["risk_level"]
            if d_str in risk_trend:
                risk_trend[d_str][r_lvl] = row["cnt"]
                
        # Top States with Canonical Normalization & Merge
        cur.execute(
            f"""
            SELECT state_name, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND state_name IS NOT NULL AND state_name != ''
            GROUP BY state_name;
            """,
            user_param
        )
        merged_states: Dict[str, int] = {}
        for row in cur.fetchall():
            norm = normalize_indian_state(row["state_name"])
            if norm:
                merged_states[norm] = merged_states.get(norm, 0) + row["cnt"]

        sorted_states = sorted(merged_states.items(), key=lambda x: x[1], reverse=True)[:5]
        top_states = [{ "state": s, "count": c } for s, c in sorted_states]
        
        return {
            "success": True,
            "role": role,
            "tenant_id": tenant_id,
            "org_name": org_name,
            "target_profile": target_profile,
            "metrics": {
                "total_searches": total_searches,
                "api_queries": api_queries,
                "reports_generated": reports_generated,
                "reports_downloaded": reports_downloaded,
                "high_risk_found": high_risk_found,
                "high_risk_pending": high_risk_pending,
                "high_risk_disposed": high_risk_disposed
            },
            "org_metrics": {
                "total_searches": org_searches,
                "org_api_queries": org_api_queries,
                "api_queries": org_api_queries,
                "reports_generated": org_reports,
                "reports_downloaded": org_downloads,
                "high_risk_found": org_high_risk,
                "high_risk_pending": org_high_risk_pending,
                "high_risk_disposed": org_high_risk_disposed
            } if is_org else None,
            "system_metrics": system_metrics,
            "search_volume": [
                {"date": d, "count": cnt} for d, cnt in search_volume_by_day.items()
            ],
            "case_types": case_types,
            "risk_trend": [
                {"date": d, "high": val["high"], "medium": val["medium"], "low": val["low"]} 
                for d, val in risk_trend.items()
            ],
            "top_states": top_states,
            "members": member_usage
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch usage stats: {e}")
    finally:
        conn.close()

@app.get("/api/stats/audit_logs")
def get_audit_logs(
    metric_type: str = "searches",
    scope: str = "user",
    target_user: Optional[str] = None,
    current_user: str = Depends(get_current_user)
):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        u_row = cur.fetchone()
        if not u_row:
            raise HTTPException(status_code=404, detail="User not found")

        role = u_row["role"] or "individual"
        tenant_id = u_row["tenant_id"]
        org_name = u_row["organization_name"]
        org_dom = u_row["organization_domain"]

        where_clauses = []
        params = []

        if target_user and target_user.strip():
            # If a specific user is targeted by super_admin or org_admin
            if role == "org_admin":
                cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (target_user.strip(),))
                t_user = cur.fetchone()
                if not t_user or t_user["role"] == "super_admin":
                    raise HTTPException(status_code=403, detail="Permission denied: Org Admin cannot view Super Admin audit logs.")
                if t_user["tenant_id"] != tenant_id and (not t_user["organization_name"] or t_user["organization_name"].lower() != (org_name or "").lower()):
                    raise HTTPException(status_code=403, detail="Permission denied to view audit logs outside your organization.")
            where_clauses.append("LOWER(q.user_email) = LOWER(?)")
            params.append(target_user.strip())
        elif scope == "admin" and role == "super_admin":
            pass  # Platform wide logs for super admin
        elif scope == "org" or (scope == "admin" and role == "org_admin"):
            if role == "org_admin":
                where_clauses.append("(q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?) OR LOWER(u.organization_domain) = LOWER(?))")
                where_clauses.append("u.role IN ('org_admin', 'org_user')")
                params.extend([tenant_id or "", (org_name or "").lower(), (org_dom or "").lower()])
            elif role == "super_admin" and (tenant_id or org_name or org_dom):
                where_clauses.append("(q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?) OR LOWER(u.organization_domain) = LOWER(?))")
                params.extend([tenant_id or "", (org_name or "").lower(), (org_dom or "").lower()])
            else:
                where_clauses.append("LOWER(q.user_email) = LOWER(?)")
                params.append(current_user)
        else:
            where_clauses.append("LOWER(q.user_email) = LOWER(?)")
            params.append(current_user)

        if metric_type == "searches":
            where_clauses.append("q.query_type IN ('interactive_search', 'screener_query')")
        elif metric_type == "reports":
            where_clauses.append("q.query_type IN ('report_generated', 'screener_upload')")
        elif metric_type == "risk":
            where_clauses.append("q.risk_level = 'high'")
        elif metric_type == "downloads":
            where_clauses.append("q.query_type = 'report_downloaded'")
        elif metric_type == "api":
            where_clauses.append("q.query_type = 'partner_api_search'")

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        cur.execute(f"""
            SELECT 
                q.id, q.user_email, q.tenant_id, q.query_type, q.state_name, 
                q.risk_level, q.case_status, q.search_query, q.details, q.created_at,
                q.ip_address, q.location_label, q.search_id, q.report_id,
                u.full_name, u.organization_name
            FROM query_logs q
            LEFT JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
            {where_sql}
            ORDER BY q.created_at DESC
            LIMIT 500;
        """, params)

        rows = cur.fetchall()
        logs = [dict(r) for r in rows]

        return {
            "success": True,
            "metric_type": metric_type,
            "scope": scope,
            "count": len(logs),
            "logs": logs
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch audit logs: {e}")
    finally:
        conn.close()

# ─────────────────────────────────────────────────────────────
#  ADMIN & ORG ADMIN USER MANAGEMENT ENDPOINTS
# ─────────────────────────────────────────────────────────────

@app.get("/api/admin/users")
def get_all_users(admin_user: str = Depends(get_current_admin_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        if not caller:
            raise HTTPException(status_code=404, detail="Admin user not found")
        
        caller_role = caller["role"] or "individual"
        caller_tenant = caller["tenant_id"]
        caller_org_name = caller["organization_name"]

        where_clause = ""
        params = []
        if caller_role == "org_admin":
            if not caller_tenant and not caller_org_name:
                raise HTTPException(status_code=400, detail="Org Admin is not assigned to an organization.")
            where_clause = "WHERE (u.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) AND u.role IN ('org_admin', 'org_user')"
            params = [caller_tenant or "", (caller_org_name or "").lower()]

        cur.execute(f"""
            SELECT 
                u.id, 
                u.email, 
                u.full_name, 
                u.role, 
                u.tenant_id, 
                u.organization_name, 
                u.organization_domain, 
                u.is_approved, 
                u.subscription_status,
                u.created_at,
                u.signup_ip,
                u.signup_location,
                u.last_login_ip,
                u.last_login_location,
                u.last_seen_at,
                COALESCE(SUM(CASE WHEN q.query_type IN ('interactive_search', 'screener_query') THEN 1 ELSE 0 END), 0) AS total_searches,
                COALESCE(SUM(CASE WHEN q.query_type IN ('report_generated', 'screener_upload') THEN 1 ELSE 0 END), 0) AS total_reports
            FROM users u
            LEFT JOIN query_logs q ON LOWER(u.email) = LOWER(q.user_email)
            {where_clause}
            GROUP BY u.id
            ORDER BY u.created_at DESC;
        """, params)
        rows = cur.fetchall()
        users = []
        org_map = {}

        for r in rows:
            u_dict = dict(r)
            u_dict["is_approved"] = bool(u_dict["is_approved"])
            u_dict["role"] = u_dict["role"] or "individual"
            u_dict["subscription_status"] = u_dict.get("subscription_status") if u_dict.get("subscription_status") is not None else ("purchased" if u_dict["role"] in ["super_admin", "org_admin", "org_user"] else "unpurchased")
            users.append(u_dict)

            # Grouping into Organizations / Domains
            org_key = u_dict["organization_name"] or u_dict["organization_domain"] or u_dict["tenant_id"] or "Individual Accounts"
            if org_key not in org_map:
                display_name = u_dict["organization_name"] or u_dict["organization_domain"] or u_dict["tenant_id"] or "Individual Accounts"
                org_map[org_key] = {
                    "organization_name": display_name,
                    "organization_domain": u_dict["organization_domain"] or None,
                    "tenant_id": u_dict["tenant_id"] or None,
                    "member_count": 0,
                    "total_searches": 0,
                    "total_reports": 0,
                    "members": []
                }
            
            org_map[org_key]["member_count"] += 1
            org_map[org_key]["total_searches"] += u_dict["total_searches"]
            org_map[org_key]["total_reports"] += u_dict["total_reports"]
            org_map[org_key]["members"].append(u_dict)

        organizations = list(org_map.values())

        return {
            "success": True,
            "total": len(users),
            "users": users,
            "organizations": organizations
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch users: {e}")
    finally:
        conn.close()


@app.get("/api/admin/user-locations")
def get_admin_user_locations(
    days: int = 30,
    audience: str = "all",          # "all" | "authenticated" | "anonymous"
    event_type: Optional[str] = None,
    country: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 200,
    admin_user: str = Depends(get_current_admin_user),
):
    """
    Admin IP & Geo-Location Analytics endpoint.
    - super_admin: platform-wide authenticated users + anonymous public visitors
    - org_admin: authenticated users belonging to their organization only
    """
    days = max(1, min(int(days or 30), 365))
    limit = max(1, min(int(limit or 200), 1000))
    audience = (audience or "all").strip().lower()
    if audience not in ("all", "authenticated", "anonymous"):
        audience = "all"

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);",
            (admin_user,),
        )
        caller = cur.fetchone()
        if not caller:
            raise HTTPException(status_code=404, detail="Admin user not found")

        caller_role = caller["role"] or "individual"
        is_super = (caller_role == "super_admin") or (
            admin_user.lower() in ("anandavelan50@gmail.com", "balasubramaniam.mohan@gmail.com", "admin@brainlyn.com")
        )
        caller_tenant = caller["tenant_id"]
        caller_org_name = caller["organization_name"]

        where_clauses = [f"a.created_at >= datetime('now', '-{days} days')"]
        params: List[Any] = []

        if not is_super:
            # org_admin: restrict strictly to authenticated members of their own organization
            audience = "authenticated"
            where_clauses.append("a.is_authenticated = 1")
            where_clauses.append(
                "(a.tenant_id = ? OR LOWER(COALESCE(u.organization_name, '')) = LOWER(?)) AND COALESCE(u.role, '') IN ('org_admin', 'org_user')"
            )
            params.extend([caller_tenant or "", (caller_org_name or "").lower()])
        else:
            if audience == "authenticated":
                where_clauses.append("a.is_authenticated = 1")
            elif audience == "anonymous":
                where_clauses.append("a.is_authenticated = 0")

        if event_type and event_type.strip() and event_type.strip().lower() != "all":
            where_clauses.append("a.event_type = ?")
            params.append(event_type.strip().lower())

        if country and country.strip() and country.strip().lower() != "all":
            where_clauses.append("LOWER(COALESCE(a.country, '')) = LOWER(?)")
            params.append(country.strip())

        if search and search.strip():
            like_val = f"%{search.strip().lower()}%"
            where_clauses.append(
                "("
                "LOWER(COALESCE(a.user_email, '')) LIKE ? OR "
                "LOWER(COALESCE(u.full_name, '')) LIKE ? OR "
                "LOWER(COALESCE(a.ip_address, '')) LIKE ? OR "
                "LOWER(COALESCE(a.city, '')) LIKE ? OR "
                "LOWER(COALESCE(a.region, '')) LIKE ? OR "
                "LOWER(COALESCE(a.country, '')) LIKE ? OR "
                "LOWER(COALESCE(a.isp, '')) LIKE ? OR "
                "LOWER(COALESCE(a.path, '')) LIKE ?"
                ")"
            )
            params.extend([like_val] * 8)

        where_sql = "WHERE " + " AND ".join(where_clauses)

        # 1. Summary KPIs
        cur.execute(
            f"""
            SELECT
                COUNT(*) AS total_events,
                COUNT(DISTINCT a.ip_address) AS unique_ips,
                COUNT(DISTINCT CASE WHEN a.country IS NOT NULL AND a.country NOT IN ('', 'Unknown') THEN a.country END) AS unique_countries,
                COUNT(DISTINCT CASE WHEN a.city IS NOT NULL AND a.city NOT IN ('', 'Unknown') THEN a.city || ', ' || COALESCE(a.country, '') END) AS unique_cities,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 1 AND a.user_email IS NOT NULL THEN LOWER(a.user_email) END) AS active_users,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 0 THEN COALESCE(NULLIF(a.visitor_id, ''), a.ip_address) END) AS anonymous_visitors
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql};
            """,
            params,
        )
        kpi_row = cur.fetchone()
        summary = {
            "total_events": int(kpi_row["total_events"] or 0),
            "unique_ips": int(kpi_row["unique_ips"] or 0),
            "unique_countries": int(kpi_row["unique_countries"] or 0),
            "unique_cities": int(kpi_row["unique_cities"] or 0),
            "active_users": int(kpi_row["active_users"] or 0),
            "anonymous_visitors": int(kpi_row["anonymous_visitors"] or 0),
        }

        # 2. Breakdown by Country
        cur.execute(
            f"""
            SELECT
                COALESCE(NULLIF(a.country, ''), 'Unknown') AS country,
                COALESCE(a.country_code, '') AS country_code,
                COUNT(*) AS events,
                COUNT(DISTINCT a.ip_address) AS unique_ips,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 1 THEN LOWER(a.user_email) END) AS authenticated_users,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 0 THEN COALESCE(NULLIF(a.visitor_id, ''), a.ip_address) END) AS anonymous_visitors
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql}
            GROUP BY COALESCE(NULLIF(a.country, ''), 'Unknown'), COALESCE(a.country_code, '')
            ORDER BY events DESC
            LIMIT 25;
            """,
            params,
        )
        by_country = [dict(r) for r in cur.fetchall()]

        # 3. Breakdown by City (with avg coordinates for optional map plotting)
        cur.execute(
            f"""
            SELECT
                COALESCE(NULLIF(a.city, ''), 'Unknown') AS city,
                COALESCE(a.region, '') AS region,
                COALESCE(NULLIF(a.country, ''), 'Unknown') AS country,
                COALESCE(a.country_code, '') AS country_code,
                AVG(a.latitude) AS latitude,
                AVG(a.longitude) AS longitude,
                COUNT(*) AS events,
                COUNT(DISTINCT a.ip_address) AS unique_ips,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 1 THEN LOWER(a.user_email) END) AS authenticated_users,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 0 THEN COALESCE(NULLIF(a.visitor_id, ''), a.ip_address) END) AS anonymous_visitors
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql}
            GROUP BY
                COALESCE(NULLIF(a.city, ''), 'Unknown'),
                COALESCE(a.region, ''),
                COALESCE(NULLIF(a.country, ''), 'Unknown'),
                COALESCE(a.country_code, '')
            ORDER BY events DESC
            LIMIT 30;
            """,
            params,
        )
        by_city = [dict(r) for r in cur.fetchall()]

        # 4. Recent Activity Feed
        cur.execute(
            f"""
            SELECT
                a.id, a.user_email, a.visitor_id, a.is_authenticated, a.event_type,
                a.ip_address, a.country, a.country_code, a.region, a.city,
                a.latitude, a.longitude, a.isp, a.user_agent, a.device_type,
                a.path, a.referrer, a.created_at,
                u.full_name, u.role, u.organization_name
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql}
            ORDER BY a.created_at DESC
            LIMIT ?;
            """,
            params + [limit],
        )
        recent_activity = []
        for r in cur.fetchall():
            item = dict(r)
            item["is_authenticated"] = bool(item["is_authenticated"])
            item["location_label"] = format_location_label(item)
            recent_activity.append(item)

        return {
            "success": True,
            "days": days,
            "audience": audience,
            "is_super_admin": is_super,
            "summary": summary,
            "by_country": by_country,
            "by_city": by_city,
            "recent_activity": recent_activity,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch user locations: {e}")
    finally:
        conn.close()


@app.get("/api/admin/user-access-history")
def get_user_access_history(
    email: Optional[str] = None,
    user_id: Optional[int] = None,
    limit: int = 100,
    admin_user: str = Depends(get_current_admin_user),
):
    """Per-user IP & geographic access history for admins."""
    limit = max(1, min(int(limit or 100), 500))
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);",
            (admin_user,),
        )
        caller = cur.fetchone()
        if not caller:
            raise HTTPException(status_code=404, detail="Admin user not found")

        caller_role = caller["role"] or "individual"
        is_super = (caller_role == "super_admin") or (
            admin_user.lower() in ("anandavelan50@gmail.com", "balasubramaniam.mohan@gmail.com", "admin@brainlyn.com")
        )

        if user_id is not None:
            cur.execute(
                "SELECT id, email, full_name, role, tenant_id, organization_name, signup_ip, signup_location, last_login_ip, last_login_location, last_seen_at FROM users WHERE id = ?;",
                (user_id,),
            )
        elif email and email.strip():
            cur.execute(
                "SELECT id, email, full_name, role, tenant_id, organization_name, signup_ip, signup_location, last_login_ip, last_login_location, last_seen_at FROM users WHERE LOWER(email) = LOWER(?);",
                (email.strip(),),
            )
        else:
            raise HTTPException(status_code=400, detail="Either 'email' or 'user_id' is required.")

        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Target user not found.")

        if not is_super:
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Org Admin cannot inspect Super Admin access history.")
            if target["tenant_id"] != caller["tenant_id"] and (
                not target["organization_name"]
                or target["organization_name"].lower() != (caller["organization_name"] or "").lower()
            ):
                raise HTTPException(status_code=403, detail="Permission denied outside your organization.")

        target_email = target["email"]
        cur.execute(
            """
            SELECT
                id, event_type, ip_address, country, country_code, region, city,
                latitude, longitude, isp, user_agent, device_type, path, created_at
            FROM user_access_logs
            WHERE LOWER(user_email) = LOWER(?)
            ORDER BY created_at DESC
            LIMIT ?;
            """,
            (target_email, limit),
        )
        history = []
        distinct_ips = set()
        distinct_locations = set()
        for r in cur.fetchall():
            item = dict(r)
            loc = format_location_label(item)
            item["location_label"] = loc
            if item.get("ip_address"):
                distinct_ips.add(item["ip_address"])
            if loc and loc != "Unknown":
                distinct_locations.add(loc)
            history.append(item)

        return {
            "success": True,
            "user": dict(target),
            "unique_ip_count": len(distinct_ips),
            "unique_ips": sorted(distinct_ips),
            "unique_locations": sorted(distinct_locations),
            "history": history,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch user access history: {e}")
    finally:
        conn.close()

@app.get("/api/admin/billing/report")
def get_billing_report(
    entity_type: str = "organization",
    target_id: Optional[str] = None,
    billing_month: Optional[str] = "all",
    rate_search: float = 0.05,
    rate_report: float = 0.25,
    rate_api: float = 0.03,
    rate_risk: Optional[float] = None,
    current_user: str = Depends(get_current_admin_user)
):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        import random, datetime

        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        caller_rec = cur.fetchone()
        caller_role = caller_rec["role"] if caller_rec else "individual"

        where_clauses = []
        params = []

        billed_to = {
            "entity_type": entity_type,
            "organization_name": "Individual Account",
            "organization_domain": None,
            "tenant_id": None,
            "admin_email": target_id or "N/A",
            "full_name": "Individual Billed Account"
        }

        user_emails = []
        if entity_type == "organization" and target_id:
            clean_target = target_id.strip()
            role_filter = "AND role IN ('org_admin', 'org_user')" if caller_role == "org_admin" else ""
            cur.execute(f"""
                SELECT email, organization_name, organization_domain, tenant_id, full_name, role 
                FROM users 
                WHERE (tenant_id = ? OR LOWER(organization_domain) = LOWER(?) OR LOWER(organization_name) = LOWER(?)) {role_filter};
            """, (clean_target, clean_target, clean_target))
            org_users = cur.fetchall()
            for u_r in org_users:
                user_emails.append(u_r["email"].lower())
                if u_r["role"] in ["org_admin", "super_admin"] or not billed_to["tenant_id"]:
                    billed_to["tenant_id"] = u_r["tenant_id"] or clean_target
                    billed_to["organization_name"] = u_r["organization_name"] or clean_target
                    billed_to["organization_domain"] = u_r["organization_domain"]
                    billed_to["admin_email"] = u_r["email"]
                    billed_to["full_name"] = u_r["full_name"] or u_r["email"]

            if not billed_to["tenant_id"]:
                billed_to["organization_name"] = clean_target
                billed_to["tenant_id"] = clean_target

            if user_emails:
                placeholders = ",".join(["?"] * len(user_emails))
                where_clauses.append(f"(q.tenant_id = ? OR LOWER(q.user_email) IN ({placeholders}))")
                params.append(clean_target)
                params.extend(user_emails)
            else:
                where_clauses.append("q.tenant_id = ?")
                params.append(clean_target)

        elif entity_type == "individual" and target_id:
            clean_target = target_id.strip().lower()
            cur.execute("SELECT email, full_name, role, organization_name, organization_domain, tenant_id FROM users WHERE LOWER(email) = ?;", (clean_target,))
            u_row = cur.fetchone()
            if u_row:
                if caller_role == "org_admin" and u_row["role"] == "super_admin":
                    raise HTTPException(status_code=403, detail="Permission denied: Org Admin cannot view Super Admin billing.")
                billed_to["admin_email"] = u_row["email"]
                billed_to["full_name"] = u_row["full_name"] or u_row["email"]
                billed_to["organization_name"] = u_row["organization_name"] or "Individual Account"
                billed_to["organization_domain"] = u_row["organization_domain"]
                billed_to["tenant_id"] = u_row["tenant_id"]
            
            where_clauses.append("LOWER(q.user_email) = ?")
            params.append(clean_target)

        # Billing Month Filter
        if billing_month and billing_month != "all":
            where_clauses.append("strftime('%Y-%m', q.created_at) = ?")
            params.append(billing_month)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        # Fetch Aggregated Counts using fast indexed queries
        cur.execute(f"""
            SELECT 
                SUM(CASE WHEN q.query_type IN ('interactive_search', 'screener_query') THEN 1 ELSE 0 END) as total_searches,
                SUM(CASE WHEN q.query_type IN ('report_generated', 'screener_upload') THEN 1 ELSE 0 END) as total_reports,
                SUM(CASE WHEN q.query_type = 'partner_api_search' THEN 1 ELSE 0 END) as total_api,
                SUM(CASE WHEN q.query_type = 'report_downloaded' THEN 1 ELSE 0 END) as total_downloads
            FROM query_logs q
            {where_sql};
        """, params)

        summary_row = cur.fetchone()
        searches_cnt = (summary_row["total_searches"] or 0) if summary_row else 0
        reports_cnt = (summary_row["total_reports"] or 0) if summary_row else 0
        api_cnt = (summary_row["total_api"] or 0) if summary_row else 0
        downloads_cnt = (summary_row["total_downloads"] or 0) if summary_row else 0

        search_amount = round(searches_cnt * rate_search, 2)
        report_amount = round(reports_cnt * rate_report, 2)
        api_amount = round(api_cnt * rate_api, 2)
        subtotal = round(search_amount + report_amount + api_amount, 2)
        tax_rate = 0.08
        tax_amount = round(subtotal * tax_rate, 2)
        total_amount = round(subtotal + tax_amount, 2)

        now = datetime.datetime.now()
        inv_no = f"INV-{now.strftime('%Y%m')}-{random.randint(1000, 9999)}"

        line_items = [
            {
                "description": "Interactive & Screener Database Searches",
                "volume": searches_cnt,
                "rate": f"${rate_search:.2f} / search",
                "amount": f"${search_amount:.2f}"
            },
            {
                "description": "AI Legal Analysis Reports Generated",
                "volume": reports_cnt,
                "rate": f"${rate_report:.2f} / report",
                "amount": f"${report_amount:.2f}"
            },
            {
                "description": "Partner REST API v1 Enterprise Queries",
                "volume": api_cnt,
                "rate": f"${rate_api:.2f} / query",
                "amount": f"${api_amount:.2f}"
            },
            {
                "description": "PDF / Excel Audit Export Access",
                "volume": downloads_cnt,
                "rate": "Included",
                "amount": "$0.00"
            }
        ]

        # Fetch Itemized Audit Logs for Reconciliation
        cur.execute(f"""
            SELECT 
                q.id, q.user_email, q.query_type, q.state_name, q.risk_level, 
                q.search_query, q.details, q.created_at
            FROM query_logs q
            {where_sql}
            ORDER BY q.created_at DESC
            LIMIT 100;
        """, params)

        rows = cur.fetchall()
        itemized_logs = [dict(r) for r in rows]

        return {
            "success": True,
            "invoice_no": inv_no,
            "date_generated": now.strftime("%B %d, %Y"),
            "billing_month": billing_month,
            "billed_to": billed_to,
            "issuer": {
                "company": "Watch Dog AI — Person Check & Verification",
                "department": "Enterprise Billing Operations",
                "email": "billing@watchdog.ai",
                "website": "https://watchdog.ai"
            },
            "line_items": line_items,
            "subtotal": f"${subtotal:.2f}",
            "tax_rate": "8%",
            "tax_amount": f"${tax_amount:.2f}",
            "total_amount": f"${total_amount:.2f}",
            "itemized_logs": itemized_logs
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate billing report: {e}")
    finally:
        conn.close()

@app.post("/api/admin/users")
def create_user_by_admin(req: CreateUserRequest, admin_user: str = Depends(get_current_admin_user)):
    email = req.email.lower().strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address.")
    
    password = req.password or "User@123"
    role = req.role.lower().strip()

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "individual"
        
        if caller_role == "org_admin":
            # Org admin can only create org_user or org_admin within their tenant
            if role not in ["org_admin", "org_user"]:
                role = "org_user"
            tenant_id = caller["tenant_id"]
            org_name = caller["organization_name"]
            org_dom = caller["organization_domain"]
        else:
            valid_roles = ["super_admin", "org_admin", "org_user", "individual", "user"]
            if role not in valid_roles:
                raise HTTPException(status_code=400, detail=f"Invalid role. Options are: {', '.join(valid_roles)}")
            tenant_id = req.tenant_id
            org_name = req.organization_name
            org_dom = req.organization_domain
            if role == "individual":
                tenant_id = None
                org_name = None
                org_dom = None
            else:
                if not tenant_id and org_dom:
                    clean_dom = org_dom.replace(".", "-").lower()
                    tenant_id = f"ORG-{clean_dom}"
                elif not tenant_id and org_name:
                    clean_name = "".join(c for c in org_name if c.isalnum()).lower()
                    tenant_id = f"ORG-{clean_name}"

        try:
            from api.auth import hash_password
        except ImportError:
            from auth import hash_password

        cur.execute("SELECT id FROM users WHERE LOWER(email) = ?;", (email,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="User with this email already exists.")
            
        hashed_pwd = hash_password(password)

        cur.execute("""
            INSERT INTO users (email, password_hash, full_name, role, tenant_id, organization_name, organization_domain, is_approved)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1);
        """, (email, hashed_pwd, req.full_name or email.split("@")[0], role, tenant_id, org_name, org_dom))
        conn.commit()
        new_id = cur.lastrowid
        return {
            "success": True,
            "message": f"User '{email}' provisioned successfully.",
            "user_id": new_id,
            "role": role,
            "tenant_id": tenant_id
        }
    finally:
        conn.close()

@app.post("/api/admin/organizations")
def create_organization_by_admin(req: CreateOrgRequest, admin_user: str = Depends(get_current_admin_user)):
    org_name = req.organization_name.strip()
    if not org_name:
        raise HTTPException(status_code=400, detail="Organization name is required.")
        
    domain = (req.organization_domain or "").strip().lower()
    clean_key = domain.replace(".", "-") if domain else "".join(c for c in org_name if c.isalnum()).lower()
    tenant_id = f"ORG-{clean_key}"
    
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        
        # If admin_email provided, assign or create the org_admin
        admin_email = (req.admin_email or "").strip().lower()
        if admin_email:
            try:
                from api.auth import hash_password
            except ImportError:
                from auth import hash_password
                
            cur.execute("SELECT id FROM users WHERE LOWER(email) = ?;", (admin_email,))
            existing_user = cur.fetchone()
            if existing_user:
                cur.execute("""
                    UPDATE users 
                    SET role = 'org_admin', organization_name = ?, organization_domain = ?, tenant_id = ?, is_approved = 1
                    WHERE id = ?;
                """, (org_name, domain or None, tenant_id, existing_user["id"]))
            else:
                pwd = req.admin_password or "OrgAdmin@123"
                hashed_pwd = hash_password(pwd)
                cur.execute("""
                    INSERT INTO users (email, password_hash, full_name, role, tenant_id, organization_name, organization_domain, is_approved)
                    VALUES (?, ?, ?, 'org_admin', ?, ?, ?, 1);
                """, (admin_email, hashed_pwd, req.admin_name or admin_email.split("@")[0], tenant_id, org_name, domain or None))
                
        conn.commit()
        return {
            "success": True,
            "message": f"Organization '{org_name}' created successfully.",
            "tenant_id": tenant_id,
            "organization_name": org_name,
            "organization_domain": domain
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create organization: {e}")
    finally:
        conn.close()

@app.put("/api/admin/users/{user_id}/role")
def update_user_role(user_id: int, req: UpdateRoleRequest, admin_user: str = Depends(get_current_admin_user)):
    valid_roles = ["super_admin", "org_admin", "org_user", "individual", "user"]
    role = req.role.lower().strip()
    if role not in valid_roles:
        raise HTTPException(status_code=400, detail=f"Invalid role. Options are: {', '.join(valid_roles)}")
        
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "individual"

        cur.execute("SELECT email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")

        target_role = target["role"]
        
        if caller_role == "org_admin":
            # Org admin can only manage users in their own tenant
            if target["tenant_id"] != caller["tenant_id"] and target["organization_name"] != caller["organization_name"]:
                raise HTTPException(status_code=403, detail="Permission denied to modify users outside your organization.")
            if target_role == "super_admin" or role == "super_admin":
                raise HTTPException(status_code=403, detail="Org admins cannot modify Super Admin permissions.")
            if role not in ["org_admin", "org_user"]:
                role = "org_user"
            tenant_id = caller["tenant_id"]
            org_name = caller["organization_name"]
            org_dom = caller["organization_domain"]
        else:
            tenant_id = req.tenant_id
            org_name = (req.organization_name or "").strip() or None
            org_dom = (req.organization_domain or "").strip() or None
            if org_name or org_dom:
                if not tenant_id and org_dom:
                    clean_dom = org_dom.replace(".", "-").lower()
                    tenant_id = f"ORG-{clean_dom}"
                elif not tenant_id and org_name:
                    clean_name = "".join(c for c in org_name if c.isalnum()).lower()
                    tenant_id = f"ORG-{clean_name}"
                if role == "individual":
                    role = "org_user"
            else:
                if role == "individual":
                    tenant_id = None
                    org_name = None
                    org_dom = None

        sub_status = (req.subscription_status or "").strip().lower() if req.subscription_status else None
        if sub_status:
            cur.execute("""
                UPDATE users 
                SET role = ?, organization_name = ?, organization_domain = ?, tenant_id = ?, subscription_status = ? 
                WHERE id = ?;
            """, (role, org_name, org_dom, tenant_id, sub_status, user_id))
        else:
            cur.execute("""
                UPDATE users 
                SET role = ?, organization_name = ?, organization_domain = ?, tenant_id = ? 
                WHERE id = ?;
            """, (role, org_name, org_dom, tenant_id, user_id))
        conn.commit()
        return {"success": True, "message": "User role, organization & subscription updated successfully."}
    finally:
        conn.close()

@app.put("/api/admin/users/{user_id}/status")
def update_user_status(user_id: int, req: UpdateStatusRequest, admin_user: str = Depends(get_current_admin_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "individual"

        cur.execute("SELECT email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
            
        if caller_role == "org_admin":
            if target["tenant_id"] != caller["tenant_id"] and target["organization_name"] != caller["organization_name"]:
                raise HTTPException(status_code=403, detail="Permission denied to modify users outside your organization.")
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Cannot alter Super Admin status.")

        new_status = 1 if req.is_approved else 0
        cur.execute("UPDATE users SET is_approved = ? WHERE id = ?;", (new_status, user_id))
        conn.commit()
        return {"success": True, "message": "User status updated successfully."}
    finally:
        conn.close()

@app.put("/api/admin/users/{user_id}/subscription")
def update_user_subscription(user_id: int, req: UpdateSubscriptionRequest, admin_user: str = Depends(get_current_admin_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "individual"

        cur.execute("SELECT id, email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
            
        if caller_role == "org_admin":
            if target["tenant_id"] != caller["tenant_id"] and target["organization_name"] != caller["organization_name"]:
                raise HTTPException(status_code=403, detail="Permission denied to modify users outside your organization.")
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Cannot modify Super Admin subscription.")

        valid_statuses = ["purchased", "unpurchased", "subscribed", "unsubscribed"]
        clean_status = req.subscription_status.strip().lower()
        if clean_status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of {valid_statuses}")
            
        cur.execute("UPDATE users SET subscription_status = ? WHERE id = ?;", (clean_status, user_id))
        conn.commit()
        return {"success": True, "message": f"User subscription status updated to {clean_status}.", "subscription_status": clean_status}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update subscription: {e}")
    finally:
        conn.close()

@app.delete("/api/admin/users/{user_id}")
def delete_user(user_id: int, admin_user: str = Depends(get_current_admin_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "individual"

        cur.execute("SELECT email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
            
        target_email = target["email"].lower()
        if target_email == admin_user.lower():
            raise HTTPException(status_code=400, detail="Cannot delete your own account.")
            
        if caller_role == "org_admin":
            if target["tenant_id"] != caller["tenant_id"] and target["organization_name"] != caller["organization_name"]:
                raise HTTPException(status_code=403, detail="Permission denied to delete users outside your organization.")
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Cannot delete Super Admin account.")

        cur.execute("DELETE FROM users WHERE id = ?;", (user_id,))
        cur.execute("DELETE FROM query_logs WHERE user_email = ?;", (target_email,))
        conn.commit()
        return {"success": True, "message": f"User '{target_email}' removed successfully."}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete user: {e}")
    finally:
        conn.close()




@app.get("/db-check")
def db_check(current_user: str = Depends(get_current_super_admin)):
    """Super Admin diagnostic endpoint to check PostgreSQL database connection and tables."""
    conn_str = PG_URL
    if not conn_str:
        return {"status": "error", "message": "DATABASE_URL environment variable is not set."}
    
    if conn_str.startswith("postgres://"):
        conn_str = conn_str.replace("postgres://", "postgresql://", 1)
        
    try:
        from urllib.parse import urlparse
        url = urlparse(conn_str)
        conn_kwargs = {
            "user": url.username,
            "password": url.password,
            "host": url.hostname,
            "port": url.port or 5432,
            "database": url.path.lstrip('/'),
            "sslmode": "require"
        }
        conn = psycopg2.connect(**conn_kwargs)
        with conn.cursor() as cur:
            cur.execute("SELECT schema_name FROM information_schema.schemata;")
            schemas = [r[0] for r in cur.fetchall()]
            non_system_schemas = [s for s in schemas if not s.startswith('pg_') and s != 'information_schema']
            
            tables_info = {}
            for t_name in ["lexisearch.court_records", "lexisearch.high_court_records", "lexisearch.supreme_court_records"]:
                try:
                    cur.execute(f"SELECT * FROM {t_name} LIMIT 1")
                    row = cur.fetchone()
                    tables_info[t_name] = f"Exists, Has Data: {row is not None}"
                except Exception as table_err:
                    conn.rollback()
                    tables_info[t_name] = f"Error: {table_err}"
                    
        conn.close()
        return {
            "status": "connected",
            "host": url.hostname,
            "database": url.path.lstrip('/'),
            "schemas": non_system_schemas,
            "tables": tables_info
        }
    except Exception as e:
        return {
            "status": "error",
            "message": f"Connection failed: {e}"
        }

if __name__ == "__main__":
    import uvicorn
    _clear_app_pycache()
    # Bind to 127.0.0.1 (localhost) for local security instead of 0.0.0.0 (which exposes to all network interfaces)
    # Use import string to support auto-reload
    current_dir = os.path.dirname(os.path.abspath(__file__))
    if current_dir not in sys.path:
        sys.path.insert(0, current_dir)
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
