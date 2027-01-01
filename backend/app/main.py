"""Watch Dog AI Verification API — FastAPI application entry point."""

import os
import re
import sys
import shutil
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import (
    APP_DIR,
    BACKEND_DIR,
    FRONTEND_DIR,
    SQLITE_DB_PATH,
    IS_PROD_ENV,
    ALLOWED_ORIGINS,
)
from app.core.logging_config import (
    setup_logging,
    get_logger,
    REQUEST_ID_CTX,
    REQUEST_USER_CTX,
    REQUEST_IP_CTX,
)
from app.core.observability import (
    HTTP_IN_PROGRESS,
    normalize_route_label,
    record_http_metrics,
    record_exception_metric,
    router as observability_router,
)
from app.core.security import decode_access_token
from app.core.state import _CURRENT_REQUEST_IP, _get_redis, get_current_qc_advocate

setup_logging()
logger = get_logger("watchdog.http")
from app.jobs.schedulers import start_background_schedulers, stop_background_schedulers
from app.services.cnr_service import create_cnr_router
from app.services.geoip_service import (
    extract_client_ip,
    is_bot_user_agent,
    should_record_pageview,
    record_access_event_async,
)

from app.routers import (
    pages,
    search,
    screening,
    preview,
    pay_per_search,
    payments,
    partner,
    branding,
    screener,
    health,
    auth,
    stats,
    admin,
    qc_advocate,
)


def _clear_app_pycache() -> int:
    """Removes __pycache__ directories inside the backend directory on startup."""
    removed = 0
    skip_dirs = {".venv", "venv", ".git", "node_modules"}
    for dirpath, dirnames, _ in os.walk(BACKEND_DIR):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        if "__pycache__" in dirnames:
            target = os.path.join(dirpath, "__pycache__")
            shutil.rmtree(target, ignore_errors=True)
            removed += 1
            dirnames.remove("__pycache__")
    if removed:
        print(f"[Startup] Cleared {removed} __pycache__ director{'y' if removed == 1 else 'ies'} in {BACKEND_DIR}.", flush=True)
    return removed


@asynccontextmanager
async def lifespan(app: FastAPI):
    if os.getenv("CLEAR_PYCACHE_ON_STARTUP", "false").strip().lower() in ("1", "true", "yes"):
        _clear_app_pycache()
    start_background_schedulers()
    try:
        yield
    finally:
        stop_background_schedulers()


app = FastAPI(
    title="Watch Dog AI Verification API",
    lifespan=lifespan,
    docs_url=None if IS_PROD_ENV else "/docs",
    redoc_url=None if IS_PROD_ENV else "/redoc",
    openapi_url=None if IS_PROD_ENV else "/openapi.json",
)


@app.exception_handler(StarletteHTTPException)
async def _safe_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 500:
        logger.error(
            f"HTTP {exc.status_code} on {request.method} {request.url.path}: {exc.detail}",
            extra={"event": "http_5xx", "method": request.method, "path": request.url.path, "status_code": exc.status_code},
        )
        if IS_PROD_ENV:
            return JSONResponse(status_code=exc.status_code, content={"detail": "Internal server error. Please try again later."})
    elif exc.status_code >= 400:
        logger.warning(
            f"HTTP {exc.status_code} on {request.method} {request.url.path}: {exc.detail}",
            extra={"event": "http_4xx", "method": request.method, "path": request.url.path, "status_code": exc.status_code},
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=getattr(exc, "headers", None))


@app.exception_handler(Exception)
async def _safe_unhandled_exception_handler(request: Request, exc: Exception):
    route_lbl = normalize_route_label(request)
    record_exception_metric(exc, route_lbl)
    logger.exception(
        f"Unhandled exception on {request.method} {request.url.path}: {exc}",
        extra={"event": "unhandled_exception", "method": request.method, "path": request.url.path, "route": route_lbl, "status_code": 500},
    )
    msg = "Internal server error. Please try again later." if IS_PROD_ENV else f"Internal error: {exc}"
    return JSONResponse(status_code=500, content={"detail": msg})


app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Razorpay-Signature"],
)
# Compress HTML, JSON, CSS, JS responses >= 500 bytes (6-7x smaller transfers)
app.add_middleware(GZipMiddleware, minimum_size=500)

_TRACKED_PAGE_PATHS = {
    "/", "/app", "/login", "/login.html", "/index.html",
    "/dashboard", "/dashboard.html", "/user_dashboard", "/user_dashboard.html",
    "/privacy", "/privacy.html", "/terms", "/terms.html",
    "/litigation-search", "/company-verification", "/api-documentation", "/bulk-search",
    "/about-us", "/careers", "/blog", "/contact-support",
    "/dpdp-compliance", "/refund-policy",
}

# ── Global DoS Protection: Request Body Limits & Sliding-Window Per-IP API Rate Limiter ──
_MAX_JSON_BODY_BYTES = int(os.getenv("MAX_JSON_BODY_BYTES", str(2 * 1024 * 1024)) or str(2 * 1024 * 1024))
_MAX_UPLOAD_BODY_BYTES = int(os.getenv("MAX_UPLOAD_BODY_BYTES", str(25 * 1024 * 1024)) or str(25 * 1024 * 1024))
_API_RATE_LIMIT_PER_MIN = int(os.getenv("API_RATE_LIMIT_PER_MIN", "120") or "120")
_CNR_RATE_LIMIT_PER_MIN = int(os.getenv("CNR_RATE_LIMIT_PER_MIN", "20") or "20")
_UPLOAD_PATH_PREFIXES = ("/upload-screener", "/api/branding/", "/api/qc/")
_SENSITIVE_NOSTORE_PREFIXES = (
    "/api/auth/",
    "/api/me",
    "/api/admin/",
    "/api/qc/",
    "/api/payments/",
    "/api/pay-per-search/",
)

_RL_LOCK = threading.Lock()
_RL_BUCKETS: dict[str, deque] = defaultdict(deque)


def _check_global_api_rate_limit(client_ip: str, bucket: str, max_hits: int, window_sec: float = 60.0) -> bool:
    """Returns True if request is allowed, False if rate limit exceeded (Redis + in-memory fallback)."""
    key = f"rl:api:{bucket}:{client_ip}"
    rc = _get_redis()
    if rc is not None:
        try:
            count = rc.incr(key)
            if count == 1:
                rc.expire(key, int(window_sec))
            return count <= max_hits
        except Exception:
            pass

    now = time.monotonic()
    with _RL_LOCK:
        dq = _RL_BUCKETS[key]
        while dq and (now - dq[0]) > window_sec:
            dq.popleft()
        if len(dq) >= max_hits:
            return False
        dq.append(now)
        if len(_RL_BUCKETS) > 10000:
            stale = [k for k, q in _RL_BUCKETS.items() if not q or (now - q[-1]) > window_sec]
            for k in stale[:2000]:
                _RL_BUCKETS.pop(k, None)
    return True


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    req_start = time.perf_counter()
    req_id = (request.headers.get("x-request-id") or "").strip()[:64] or uuid.uuid4().hex[:16]
    client_ip = extract_client_ip(request)
    ip_token = _CURRENT_REQUEST_IP.set(client_ip)
    req_id_token = REQUEST_ID_CTX.set(req_id)
    req_ip_token = REQUEST_IP_CTX.set(client_ip)

    # Extract authenticated user email for structured log correlation (best-effort)
    log_user = "anonymous"
    raw_tok = request.cookies.get("access_token")
    if not raw_tok:
        auth_hdr = request.headers.get("authorization") or ""
        if auth_hdr.lower().startswith("bearer "):
            raw_tok = auth_hdr[7:].strip()
    if raw_tok:
        try:
            tok_payload = decode_access_token(raw_tok)
            if tok_payload and tok_payload.get("sub"):
                log_user = str(tok_payload.get("sub")).strip().lower()
        except Exception:
            pass
    req_user_token = REQUEST_USER_CTX.set(log_user)

    path = request.url.path or "/"
    is_tracked_page = (request.method == "GET" and path in _TRACKED_PAGE_PATHS)
    existing_vid = request.cookies.get("wd_vid")
    visitor_id = existing_vid
    new_vid_generated = False

    if is_tracked_page and not visitor_id:
        visitor_id = uuid.uuid4().hex
        new_vid_generated = True

    # Global request payload size cap (DoS / memory exhaustion defense)
    if request.method in ("POST", "PUT", "PATCH"):
        content_len_raw = (request.headers.get("content-length") or "").strip()
        if content_len_raw.isdigit():
            content_len = int(content_len_raw)
            max_allowed = (
                _MAX_UPLOAD_BODY_BYTES
                if path.startswith(_UPLOAD_PATH_PREFIXES)
                else _MAX_JSON_BODY_BYTES
            )
            if content_len > max_allowed:
                logger.warning(
                    f"Payload too large rejected: {content_len} bytes on {request.method} {path}",
                    extra={"event": "payload_too_large", "method": request.method, "path": path, "status_code": 413},
                )
                _CURRENT_REQUEST_IP.reset(ip_token)
                REQUEST_ID_CTX.reset(req_id_token)
                REQUEST_IP_CTX.reset(req_ip_token)
                REQUEST_USER_CTX.reset(req_user_token)
                return JSONResponse(status_code=413, content={"detail": "Request payload too large."})

    # Global per-IP API rate limiting (protects against scraping, brute-force, and browser-launch floods)
    if path.startswith("/api/qc/cnr-lookup"):
        if not _check_global_api_rate_limit(client_ip, "cnr_lookup", _CNR_RATE_LIMIT_PER_MIN, 60.0):
            logger.warning(
                f"CNR lookup rate limit exceeded for {client_ip}",
                extra={"event": "rate_limit_exceeded", "method": request.method, "path": path, "status_code": 429},
            )
            _CURRENT_REQUEST_IP.reset(ip_token)
            REQUEST_ID_CTX.reset(req_id_token)
            REQUEST_IP_CTX.reset(req_ip_token)
            REQUEST_USER_CTX.reset(req_user_token)
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many CNR lookup requests. Please wait a minute and try again."},
                headers={"Retry-After": "60"},
            )
    elif path.startswith(("/api/", "/search", "/suggest")) and not path.startswith("/api/payments/webhook"):
        if not _check_global_api_rate_limit(client_ip, "general", _API_RATE_LIMIT_PER_MIN, 60.0):
            logger.warning(
                f"Global API rate limit exceeded for {client_ip} on {path}",
                extra={"event": "rate_limit_exceeded", "method": request.method, "path": path, "status_code": 429},
            )
            _CURRENT_REQUEST_IP.reset(ip_token)
            REQUEST_ID_CTX.reset(req_id_token)
            REQUEST_IP_CTX.reset(req_ip_token)
            REQUEST_USER_CTX.reset(req_user_token)
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please slow down and try again shortly."},
                headers={"Retry-After": "60"},
            )

    # CSRF defense-in-depth: validate Origin (or Referer fallback) on cookie-authenticated state-changing requests
    if (
        request.method in ("POST", "PUT", "DELETE", "PATCH")
        and request.cookies.get("access_token")
        and not request.headers.get("x-api-key")
        and not path.startswith("/api/payments/webhook")
    ):
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        if not origin:
            referer = (request.headers.get("referer") or "").strip()
            if referer:
                from urllib.parse import urlparse as _urlparse
                _parsed_ref = _urlparse(referer)
                if _parsed_ref.scheme and _parsed_ref.netloc:
                    origin = f"{_parsed_ref.scheme}://{_parsed_ref.netloc}".rstrip("/")

        host_origin_http = f"http://{request.headers.get('host', '')}".rstrip("/")
        host_origin_https = f"https://{request.headers.get('host', '')}".rstrip("/")
        allowed_set = {o.rstrip("/") for o in ALLOWED_ORIGINS} | {host_origin_http, host_origin_https}

        if (origin and origin not in allowed_set) or (IS_PROD_ENV and not origin):
            logger.warning(
                f"CSRF origin rejected: {origin or '<missing>'} on {request.method} {path}",
                extra={"event": "csrf_rejected", "method": request.method, "path": path, "status_code": 403},
            )
            _CURRENT_REQUEST_IP.reset(ip_token)
            REQUEST_ID_CTX.reset(req_id_token)
            REQUEST_IP_CTX.reset(req_ip_token)
            REQUEST_USER_CTX.reset(req_user_token)
            return JSONResponse(status_code=403, content={"detail": "Cross-origin request rejected."})

    HTTP_IN_PROGRESS.labels(method=request.method).inc()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
    except Exception as exc:
        duration_sec = time.perf_counter() - req_start
        route_lbl = normalize_route_label(request)
        record_http_metrics(request.method, route_lbl, 500, duration_sec)
        record_exception_metric(exc, route_lbl)
        raise
    finally:
        HTTP_IN_PROGRESS.labels(method=request.method).dec()
        duration_sec = time.perf_counter() - req_start
        route_lbl = normalize_route_label(request)
        if path != "/metrics":
            record_http_metrics(request.method, route_lbl, status_code, duration_sec)
            if not path.startswith(("/assets/", "/js/", "/css/")):
                log_level = 40 if status_code >= 500 else (30 if status_code >= 400 else 20)
                logger.log(
                    log_level,
                    f"{request.method} {path} -> {status_code} ({round(duration_sec * 1000, 1)}ms)",
                    extra={
                        "event": "http_request",
                        "method": request.method,
                        "path": path,
                        "route": route_lbl,
                        "status_code": status_code,
                        "duration_ms": round(duration_sec * 1000, 2),
                        "user_agent": (request.headers.get("user-agent") or "")[:180],
                    },
                )
        _CURRENT_REQUEST_IP.reset(ip_token)
        REQUEST_ID_CTX.reset(req_id_token)
        REQUEST_IP_CTX.reset(req_ip_token)
        REQUEST_USER_CTX.reset(req_user_token)

    response.headers["X-Request-ID"] = req_id

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    if path.startswith(_SENSITIVE_NOSTORE_PREFIXES):
        response.headers.setdefault("Cache-Control", "private, no-store, no-cache, must-revalidate")
        response.headers.setdefault("Pragma", "no-cache")
    if path.startswith("/api/") and not path.startswith("/api/orders/") and not path.endswith("/download"):
        # Zero-script strict CSP for JSON API responses
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none';",
        )
    else:
        _csp_upgrade = " upgrade-insecure-requests;" if IS_PROD_ENV else ""
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://checkout.razorpay.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "img-src 'self' data: blob: https:; "
            "connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com; "
            "frame-src 'self' https://api.razorpay.com https://checkout.razorpay.com; "
            "form-action 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'self';"
            + _csp_upgrade,
        )
    if request.url.scheme == "https" or IS_PROD_ENV:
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

    if is_tracked_page and response.status_code < 400:
        ua = request.headers.get("user-agent") or ""
        if not is_bot_user_agent(ua):
            auth_email = None
            raw_tok = request.cookies.get("access_token")
            if raw_tok:
                try:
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


class CachedStaticFiles(StaticFiles):
    """StaticFiles with browser cache headers for versioned CSS/JS/images."""
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers.setdefault(
                "Cache-Control",
                "public, max-age=604800" if IS_PROD_ENV else "public, max-age=300",
            )
        return response


SERVE_LEGACY_UI = os.getenv("SERVE_LEGACY_UI", "false").strip().lower() in ("1", "true", "yes")

# Mount static asset directories only when legacy UI mode is enabled
# (In standard decoupled mode, Vite :5173 / Nginx serves all UI & static assets; :8000 is API-only)
if SERVE_LEGACY_UI:
    if os.path.exists(os.path.join(FRONTEND_DIR, "css")):
        app.mount("/css", CachedStaticFiles(directory=os.path.join(FRONTEND_DIR, "css")), name="css")
    if os.path.exists(os.path.join(FRONTEND_DIR, "js")):
        app.mount("/js", CachedStaticFiles(directory=os.path.join(FRONTEND_DIR, "js")), name="js")
if os.path.exists(os.path.join(FRONTEND_DIR, "assets")):
    # Kept mounted for PDF/email branding assets & favicon
    app.mount("/assets", CachedStaticFiles(directory=os.path.join(FRONTEND_DIR, "assets")), name="assets")

# Register domain routers (preserve exact route priority order)
if SERVE_LEGACY_UI:
    app.include_router(pages.router)
else:
    @app.get("/", tags=["System"])
    def api_root_status():
        return {
            "service": "Watch Dog AI Verification API",
            "mode": "api_only",
            "status": "ok",
            "ui_hint": "Access UI on http://localhost:5173 (dev) or https://www.watchdogai.in (prod)",
        }

app.include_router(observability_router)
app.include_router(auth.router)
app.include_router(stats.router)
app.include_router(admin.router)
app.include_router(preview.router)
app.include_router(pay_per_search.router)
app.include_router(payments.router)
app.include_router(screening.router)
app.include_router(partner.router)
app.include_router(branding.router)
app.include_router(screener.router)
app.include_router(health.router)
app.include_router(qc_advocate.router)
app.include_router(create_cnr_router(prefix="/api/qc", auth_dependency=get_current_qc_advocate))
app.include_router(search.router)  # Mounted last because of /{filename}.pdf route


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    reload_enabled = not IS_PROD_ENV
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=port,
        reload=reload_enabled,
        reload_dirs=[APP_DIR] if reload_enabled else None,
    )
