"""
Shared Thread-Safe PostgreSQL Connection Pool for Watch Dog AI.
Eliminates ~2.1s Neon SSL TCP handshake overhead on every query by keeping
warm, keepalive-enabled connections ready for opensanctions_service, mca_service,
and main.py.
"""

import os
import threading
from contextlib import contextmanager
from urllib.parse import urlparse
from typing import Optional

import psycopg2
from psycopg2 import pool as pg_pool

_POOL_LOCK = threading.Lock()
_POOL: Optional[pg_pool.ThreadedConnectionPool] = None


def _get_pool() -> Optional[pg_pool.ThreadedConnectionPool]:
    global _POOL
    if _POOL is not None:
        return _POOL
    pg_url = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or ""
    if not pg_url:
        return None
    with _POOL_LOCK:
        if _POOL is not None:
            return _POOL
        url = urlparse(pg_url)
        _POOL = pg_pool.ThreadedConnectionPool(
            minconn=2,
            maxconn=12,
            user=url.username,
            password=url.password,
            host=url.hostname,
            port=url.port or 5432,
            database=url.path.lstrip("/"),
            sslmode="require",
            connect_timeout=6,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        )
    return _POOL


@contextmanager
def get_pg_conn():
    """
    Context manager yielding a warm PostgreSQL connection from the shared pool.
    Automatically discards broken/stale SSL connections and reconnects cleanly.
    """
    p = _get_pool()
    if p is None:
        yield None
        return

    conn = p.getconn()
    try:
        # Fast liveness check; if Neon dropped an idle SSL socket, replace it
        if conn.closed:
            p.putconn(conn, close=True)
            conn = p.getconn()
        yield conn
        if not conn.closed:
            conn.commit()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        try:
            p.putconn(conn, close=True)
        except Exception:
            pass
        raise
    except Exception:
        try:
            if not conn.closed:
                conn.rollback()
        except Exception:
            pass
        raise
    else:
        try:
            p.putconn(conn)
        except Exception:
            pass

