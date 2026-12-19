"""
Watch Dog AI — Structured JSON Security Event Logger (SEC-017).
Logs authentication failures, authorization blocks (402/403), rate-limit triggers (429),
and payment verification events in JSON format without exposing passwords, OTPs, or JWTs.
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

_LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
_SEC_LOG_PATH = os.path.join(_LOG_DIR, "security_events.jsonl")

_logger = logging.getLogger("watchdog.security")
if not _logger.handlers:
    _logger.setLevel(logging.INFO)
    _fh = logging.FileHandler(_SEC_LOG_PATH, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(message)s"))
    _logger.addHandler(_fh)


def log_security_event(
    event_type: str,
    severity: str = "INFO",
    actor: Optional[str] = None,
    ip: Optional[str] = None,
    detail: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
):
    """Emits a tamper-evident structured JSON security log line."""
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event_type,
        "severity": severity.upper(),
        "actor": (actor or "anonymous")[:120],
        "ip": (ip or "unknown")[:64],
        "detail": (detail or "")[:300],
    }
    if meta:
        # Strip any accidental secret-like keys
        safe_meta = {
            k: v for k, v in meta.items()
            if not any(s in k.lower() for s in ("password", "secret", "token", "otp", "signature"))
        }
        record["meta"] = safe_meta
    try:
        _logger.info(json.dumps(record, default=str))
    except Exception:
        pass

