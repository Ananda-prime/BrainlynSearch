"""Structured production logging for Watch Dog AI.

Captures all application, HTTP access, security, search, and error events in
machine-readable JSON (for Loki / Promtail / Grafana) with automatic log
rotation under `backend/logs/`:
  - `backend/logs/app.jsonl`     — all INFO+ application & HTTP access logs
  - `backend/logs/error.jsonl`   — WARNING+ and full exception tracebacks
  - `backend/logs/audit.jsonl`   — authentication, admin & QC audit events
"""

import json
import logging
import os
import sys
import traceback
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

IST = timezone(timedelta(hours=5, minutes=30))
from typing import Any, Dict, Optional

from app.core.config import BACKEND_DIR, IS_PROD_ENV

# Per-request correlation context
REQUEST_ID_CTX: ContextVar[str] = ContextVar("watchdog_request_id", default="-")
REQUEST_USER_CTX: ContextVar[str] = ContextVar("watchdog_request_user", default="anonymous")
REQUEST_IP_CTX: ContextVar[str] = ContextVar("watchdog_request_ip", default="-")

LOG_DIR = os.getenv("LOG_DIR", os.path.join(BACKEND_DIR, "logs"))
LOG_LEVEL_NAME = os.getenv("LOG_LEVEL", "INFO").strip().upper()
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(25 * 1024 * 1024)))  # 25 MB per file
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "10"))

_CONFIGURED = False


class JsonLogFormatter(logging.Formatter):
    """Formats every LogRecord as single-line JSON for Loki/Promtail/ELK ingestion."""

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=IST).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "service": "watchdog-ai-api",
            "env": "production" if IS_PROD_ENV else "development",
            "request_id": getattr(record, "request_id", None) or REQUEST_ID_CTX.get("-"),
            "user": getattr(record, "user", None) or REQUEST_USER_CTX.get("anonymous"),
            "client_ip": getattr(record, "client_ip", None) or REQUEST_IP_CTX.get("-"),
            "message": record.getMessage(),
        }

        # Attach structured extra fields if provided
        for key in (
            "event",
            "method",
            "path",
            "route",
            "status_code",
            "duration_ms",
            "response_bytes",
            "user_agent",
            "query",
            "result_count",
            "role",
            "error_type",
            "details",
        ):
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = val

        if record.exc_info and record.exc_info[0] is not None:
            payload["error_type"] = record.exc_info[0].__name__
            payload["traceback"] = "".join(traceback.format_exception(*record.exc_info))

        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging() -> logging.Logger:
    """Initializes root, uvicorn, and Watch Dog AI structured loggers (idempotent)."""
    global _CONFIGURED
    if _CONFIGURED:
        return logging.getLogger("watchdog")

    os.makedirs(LOG_DIR, exist_ok=True)
    level = getattr(logging, LOG_LEVEL_NAME, logging.INFO)
    json_fmt = JsonLogFormatter()

    # 1. Rotating all-events JSON log
    app_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "app.jsonl"),
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    app_handler.setLevel(level)
    app_handler.setFormatter(json_fmt)

    # 2. Rotating error-only JSON log (WARNING & ERROR & CRITICAL)
    err_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "error.jsonl"),
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    err_handler.setLevel(logging.WARNING)
    err_handler.setFormatter(json_fmt)

    # 3. Dedicated audit log (auth, admin, QC events)
    audit_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "audit.jsonl"),
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    audit_handler.setLevel(logging.INFO)
    audit_handler.setFormatter(json_fmt)

    # 4. Console stdout handler (JSON in prod, concise readable in dev)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    if IS_PROD_ENV or os.getenv("LOG_CONSOLE_JSON", "false").lower() in ("1", "true", "yes"):
        console_handler.setFormatter(json_fmt)
    else:
        dev_fmt = logging.Formatter("%(asctime)s IST [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S")
        dev_fmt.converter = lambda ts: datetime.fromtimestamp(ts, tz=IST).timetuple()
        console_handler.setFormatter(dev_fmt)

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers = [console_handler, app_handler, err_handler]

    # Dedicated audit logger propagates to app.jsonl as well as writing to audit.jsonl
    audit_logger = logging.getLogger("watchdog.audit")
    audit_logger.setLevel(logging.INFO)
    audit_logger.addHandler(audit_handler)

    # Reduce noisy third-party loggers while keeping warnings/errors
    for noisy in ("urllib3", "elasticsearch", "elastic_transport", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True
    wd_logger = logging.getLogger("watchdog")
    wd_logger.info(
        "Structured logging initialized",
        extra={"event": "logging_initialized", "details": {"log_dir": LOG_DIR, "level": LOG_LEVEL_NAME}},
    )
    return wd_logger


def get_logger(name: str = "watchdog") -> logging.Logger:
    if not _CONFIGURED:
        setup_logging()
    return logging.getLogger(name)


def log_audit_event(
    event: str,
    message: str,
    *,
    user: Optional[str] = None,
    role: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    level: int = logging.INFO,
) -> None:
    """Writes a structured security/business audit event to `audit.jsonl` and `app.jsonl`."""
    logger = get_logger("watchdog.audit")
    logger.log(
        level,
        message,
        extra={
            "event": event,
            "user": user or REQUEST_USER_CTX.get("anonymous"),
            "role": role,
            "details": details,
        },
    )

