"""Watch Dog AI Verification API — FastAPI application entry point."""

import os
import sys
import shutil
import uuid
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
from app.core.security import decode_access_token
from app.core.state import _CURRENT_REQUEST_IP, _get_redis
from app.jobs.schedulers import start_background_schedulers, stop_background_schedulers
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
    if exc.status_code >= 500 and IS_PROD_ENV:
        print(f"[ProdError500] {request.method} {request.url.path}: {exc.detail}", flush=True)
        return JSONResponse(status_code=exc.status_code, content={"detail": "Internal server error. Please try again later."})
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=getattr(exc, "headers", None))


@app.exception_handler(Exception)
async def _safe_unhandled_exception_handler(request: Request, exc: Exception):
    print(f"[UnhandledError] {request.method} {request.url.path}: {exc}", flush=True)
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

    # CSRF defense-in-depth: validate Origin header on cookie-authenticated state-changing requests
    if (
        request.method in ("POST", "PUT", "DELETE", "PATCH")
        and request.cookies.get("access_token")
        and not request.headers.get("x-api-key")
        and not path.startswith("/api/payments/webhook")
    ):
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        if origin:
            host_origin_http = f"http://{request.headers.get('host', '')}".rstrip("/")
            host_origin_https = f"https://{request.headers.get('host', '')}".rstrip("/")
            allowed_set = {o.rstrip("/") for o in ALLOWED_ORIGINS} | {host_origin_http, host_origin_https}
            if origin not in allowed_set:
                _CURRENT_REQUEST_IP.reset(ip_token)
                return JSONResponse(status_code=403, content={"detail": "Cross-origin request rejected."})

    try:
        response = await call_next(request)
    finally:
        _CURRENT_REQUEST_IP.reset(ip_token)

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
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
        "object-src 'none'; base-uri 'self'; frame-ancestors 'self';"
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
