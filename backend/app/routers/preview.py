"""Public landing stats, client config, zero-leak preview search, and support inquiry."""

import os
import re
import time
import secrets as _secrets
import threading
import psycopg2
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, HTTPException, Depends, Request, BackgroundTasks

from app.core.config import FRONTEND_DIR
from app.core.cache import generate_cache_key, get_cached_result, set_cached_result
from app.core.state import (
    SQLITE_DB_PATH,
    get_sqlite_conn,
    get_db_connection,
    get_current_user,
    _is_criminal_record_py,
    _mask_text_hint,
    _get_pricing_config,
    _PREVIEW_LOCK,
    _PREVIEW_STORE,
    _PREVIEW_TTL,
    _check_public_preview_rate_limit,
)
from app.routers.search import search_records
from app.schemas.models import SearchRequest, PublicPreviewRequest, SupportInquiryRequest
from app.services.geoip_service import extract_client_ip

router = APIRouter()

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


@router.get("/api/public/stats")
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



@router.get("/api/public/client-config")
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


@router.post("/api/public/preview-search")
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
                rows = res.get("data") or res.get("results") or []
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
            from app.services.opensanctions_service import screen_subject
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
            from app.services.mca_service import screen_mca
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
            from app.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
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


@router.get("/api/preview/{preview_token}")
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


@router.post("/api/public/support-inquiry")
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
        from app.core.logging import log_security_event
        log_security_event("support_inquiry_created", "INFO", actor=email, detail=f"ticket={ticket_id} topic={topic} ip={client_ip}")
    except Exception:
        pass

    return {
        "success": True,
        "ticket_id": ticket_id,
        "message": f"Thank you, {name}! Ticket {ticket_id} has been logged. Our team will reach out to {email} shortly.",
    }


from pydantic import BaseModel as _BaseModel


class SalesCallbackRequest(_BaseModel):
    company_name: str
    work_email: str
    phone: str
    industry: str
    message: str
    plan: Optional[str] = "enterprise"


@router.post("/api/public/sales-callback")
def submit_sales_callback(req: SalesCallbackRequest, request: Request):
    """
    Captures Contact Sales / Request Callback leads from Professional & Enterprise pricing cards.
    Stores in SQLite (support_inquiries) and emails details to SALES_INQUIRY_EMAIL.
    """
    client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    _check_public_preview_rate_limit(client_ip)

    company = (req.company_name or "").strip()[:140]
    email = (req.work_email or "").strip().lower()[:160]
    phone_digits = "".join(ch for ch in (req.phone or "") if ch.isdigit())[-10:]
    industry = (req.industry or "").strip()[:100]
    message = (req.message or "").strip()[:1500]
    plan = (req.plan or "enterprise").strip().lower()[:30]

    if len(company) < 2:
        raise HTTPException(status_code=400, detail="Please enter your company name.")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(status_code=400, detail="Please enter a valid work email address.")
    if len(phone_digits) < 10:
        raise HTTPException(status_code=400, detail="Please enter a valid 10-digit phone number.")
    if not industry:
        raise HTTPException(status_code=400, detail="Please select your industry type.")
    if len(message) < 5:
        raise HTTPException(status_code=400, detail="Please elaborate on the requirements you are looking to solve.")

    ticket_id = f"SALES-{_secrets.token_hex(3).upper()}"
    full_msg = f"[Plan: {plan.title()}] [Industry: {industry}] {message}"
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO support_inquiries (ticket_id, name, email, phone, topic, message, client_ip, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'open');
            """,
            (ticket_id, company, email, f"+91{phone_digits}", f"sales_{plan}", full_msg, client_ip),
        )
        conn.commit()
    finally:
        conn.close()

    email_sent = False
    try:
        from app.core.security import send_sales_inquiry_email
        email_sent = send_sales_inquiry_email(
            ticket_id=ticket_id,
            plan=plan,
            company_name=company,
            work_email=email,
            phone=phone_digits,
            industry=industry,
            message=message,
            client_ip=client_ip,
        )
    except Exception as mail_err:
        print(f"[SalesCallback] Email warning: {mail_err}")

    try:
        from app.core.logging import log_security_event
        log_security_event("sales_callback_requested", "INFO", actor=email, detail=f"ticket={ticket_id} plan={plan} company={company} ip={client_ip}")
    except Exception:
        pass

    return {
        "success": True,
        "ticket_id": ticket_id,
        "email_sent": email_sent,
        "message": f"Thank you! Your callback request ({ticket_id}) has been submitted. Our sales team will reach out to you shortly.",
    }


