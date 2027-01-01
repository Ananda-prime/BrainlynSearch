"""Super-admin cache diagnostics and database health check endpoints."""

import os
import json
import psycopg2
from fastapi import APIRouter, HTTPException, Depends

from app.core.config import IS_PROD_ENV
from app.core.state import es, PG_URL, get_current_super_admin

router = APIRouter()

@router.get("/cache-stats")
def get_cache_stats(current_user: str = Depends(get_current_super_admin)):
    """Super Admin endpoint to visually check Redis cache status."""
    try:
        from app.core.cache import redis_client
            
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

@router.get("/clear-cache")
def clear_cache(current_user: str = Depends(get_current_super_admin)):
    """Super Admin endpoint to clear all search cache from Redis."""
    try:
        from app.core.cache import redis_client
            
        if not redis_client:
            return {"status": "error", "message": "Redis is not connected."}
        
        keys = redis_client.keys("search:*")
        if keys:
            redis_client.delete(*keys)
        return {"status": "success", "message": f"Cleared {len(keys)} cached search queries."}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@router.get("/cache-dump")
def cache_dump(current_user: str = Depends(get_current_super_admin)):
    """Super Admin diagnostic endpoint (disabled in production)."""
    if os.getenv("NODE_ENV", "development").strip().lower() in ("production", "prod"):
        raise HTTPException(status_code=403, detail="Cache dump is disabled in production.")
    try:
        from app.core.cache import redis_client
            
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


@router.get("/db-check")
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
            "message": "Database connection failed." if IS_PROD_ENV else f"Connection failed: {e}"
        }


