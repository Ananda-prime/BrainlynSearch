"""Prometheus metrics & production observability for Watch Dog AI.

Exposes `/metrics` in standard Prometheus text exposition format for Grafana
dashboards and Alertmanager, plus `/healthz` for load-balancer / container probes.

Metrics exported:
  - watchdog_http_requests_total{method, route, status_class, status_code}
  - watchdog_http_request_duration_seconds{method, route} (histogram for p50/p95/p99)
  - watchdog_http_requests_in_progress{method}
  - watchdog_http_errors_total{method, route, status_code}
  - watchdog_unhandled_exceptions_total{exception_type, route}
  - watchdog_db_users_total{role}
  - watchdog_qc_requests_total{status}
  - watchdog_process_uptime_seconds
  - watchdog_app_info{version, env}
  - Standard Python process CPU, memory (RSS), open FDs, and GC metrics
"""

import hmac
import os
import re
import time
from typing import Tuple

from fastapi import APIRouter, HTTPException, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    Info,
    generate_latest,
)

from app.core.config import IS_PROD_ENV
from app.core.logging_config import get_logger
from app.core.state import get_sqlite_conn, _get_redis

logger = get_logger("watchdog.observability")

_START_TIME = time.time()

# ── HTTP Traffic & Load Metrics ──────────────────────────────────────────────
HTTP_REQUESTS_TOTAL = Counter(
    "watchdog_http_requests_total",
    "Total HTTP requests handled by Watch Dog AI API",
    ["method", "route", "status_code", "status_class"],
)

HTTP_REQUEST_DURATION = Histogram(
    "watchdog_http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)

HTTP_IN_PROGRESS = Gauge(
    "watchdog_http_requests_in_progress",
    "Number of HTTP requests currently being processed",
    ["method"],
)

HTTP_ERRORS_TOTAL = Counter(
    "watchdog_http_errors_total",
    "Total HTTP 4xx/5xx error responses",
    ["method", "route", "status_code"],
)

UNHANDLED_EXCEPTIONS_TOTAL = Counter(
    "watchdog_unhandled_exceptions_total",
    "Total unhandled exceptions in API handlers",
    ["exception_type", "route"],
)

# ── Business & Platform Health Gauges (updated on scrape, throttled) ─────────
DB_USERS_GAUGE = Gauge(
    "watchdog_db_users_total",
    "Total registered users by role",
    ["role"],
)

QC_REQUESTS_GAUGE = Gauge(
    "watchdog_qc_requests_total",
    "Legal QC verification requests by status",
    ["status"],
)

REDIS_UP_GAUGE = Gauge(
    "watchdog_redis_up",
    "1 if Redis cache is reachable, 0 otherwise",
)

SQLITE_UP_GAUGE = Gauge(
    "watchdog_sqlite_up",
    "1 if SQLite database is reachable, 0 otherwise",
)

UPTIME_GAUGE = Gauge(
    "watchdog_process_uptime_seconds",
    "Process uptime in seconds",
)

APP_INFO = Info("watchdog_app", "Watch Dog AI API build & environment info")
APP_INFO.info({
    "service": "watchdog-ai-api",
    "env": "production" if IS_PROD_ENV else "development",
})

# Avoid high-cardinality labels by normalizing numeric/UUID/CNR path segments
_UUID_RE = re.compile(r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_NUM_RE = re.compile(r"/\d+(?=/|$)")
_PDF_RE = re.compile(r"/[^/]+\.pdf$", re.IGNORECASE)

_LAST_GAUGE_REFRESH = 0.0
_GAUGE_REFRESH_INTERVAL = 15.0  # seconds


def normalize_route_label(request: Request) -> str:
    """Returns a low-cardinality route template (e.g., /api/admin/users/{user_id}/role)."""
    route = request.scope.get("route")
    if route is not None and getattr(route, "path", None):
        return str(route.path)
    path = request.url.path or "/"
    if path.startswith(("/assets/", "/js/", "/css/")):
        return "/static/*"
    path = _UUID_RE.sub("/{uuid}", path)
    path = _NUM_RE.sub("/{id}", path)
    path = _PDF_RE.sub("/{file}.pdf", path)
    return path[:120]


def record_http_metrics(method: str, route: str, status_code: int, duration_seconds: float) -> None:
    status_str = str(status_code)
    status_class = f"{status_code // 100}xx"
    HTTP_REQUESTS_TOTAL.labels(
        method=method,
        route=route,
        status_code=status_str,
        status_class=status_class,
    ).inc()
    HTTP_REQUEST_DURATION.labels(method=method, route=route).observe(duration_seconds)
    if status_code >= 400:
        HTTP_ERRORS_TOTAL.labels(method=method, route=route, status_code=status_str).inc()


def record_exception_metric(exc: Exception, route: str) -> None:
    UNHANDLED_EXCEPTIONS_TOTAL.labels(
        exception_type=type(exc).__name__,
        route=route,
    ).inc()


def _refresh_platform_gauges() -> Tuple[bool, bool]:
    """Refreshes lightweight DB/Redis health & business gauges (at most every 15s)."""
    global _LAST_GAUGE_REFRESH
    now = time.time()
    UPTIME_GAUGE.set(max(0.0, now - _START_TIME))

    if (now - _LAST_GAUGE_REFRESH) < _GAUGE_REFRESH_INTERVAL:
        return True, bool(_get_redis())
    _LAST_GAUGE_REFRESH = now

    sqlite_ok = False
    try:
        conn = get_sqlite_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT COALESCE(role, 'unknown') AS role, COUNT(*) AS cnt FROM users GROUP BY role;")
            for row in cur.fetchall():
                DB_USERS_GAUGE.labels(role=str(row["role"])).set(int(row["cnt"]))

            cur.execute("SELECT COALESCE(status, 'unknown') AS st, COUNT(*) AS cnt FROM qc_requests GROUP BY status;")
            for row in cur.fetchall():
                QC_REQUESTS_GAUGE.labels(status=str(row["st"])).set(int(row["cnt"]))
            sqlite_ok = True
        finally:
            conn.close()
    except Exception as e:
        logger.warning("Failed refreshing SQLite observability gauges", extra={"event": "metrics_sqlite_warn", "details": str(e)})
    SQLITE_UP_GAUGE.set(1 if sqlite_ok else 0)

    redis_ok = False
    try:
        r = _get_redis()
        if r is not None:
            r.ping()
            redis_ok = True
    except Exception:
        redis_ok = False
    REDIS_UP_GAUGE.set(1 if redis_ok else 0)

    return sqlite_ok, redis_ok


router = APIRouter(tags=["Observability"])


@router.get("/metrics", include_in_schema=False)
def prometheus_metrics(request: Request):
    """Prometheus scrape endpoint. Protected via METRICS_TOKEN (mandatory in production)."""
    metrics_token = (os.getenv("METRICS_TOKEN") or "").strip()
    if IS_PROD_ENV and not metrics_token:
        raise HTTPException(status_code=403, detail="Metrics endpoint is disabled until METRICS_TOKEN is configured.")
    if metrics_token:
        auth_hdr = (request.headers.get("authorization") or "").strip()
        token_hdr = (request.headers.get("x-metrics-token") or "").strip()
        expected_bearer = f"Bearer {metrics_token}"
        valid_bearer = hmac.compare_digest(auth_hdr, expected_bearer)
        valid_header = hmac.compare_digest(token_hdr, metrics_token)
        if not (valid_bearer or valid_header):
            raise HTTPException(status_code=401, detail="Invalid metrics token.")

    _refresh_platform_gauges()
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.get("/healthz")
def healthz():
    """Lightweight liveness/readiness probe for load balancers, Docker, and Grafana."""
    sqlite_ok, redis_ok = _refresh_platform_gauges()
    return {
        "status": "ok" if sqlite_ok else "degraded",
        "service": "watchdog-ai-api",
        "uptime_seconds": round(max(0.0, time.time() - _START_TIME), 2),
        "checks": {
            "sqlite": "up" if sqlite_ok else "down",
            "redis": "up" if redis_ok else "in_memory_fallback",
        },
    }

