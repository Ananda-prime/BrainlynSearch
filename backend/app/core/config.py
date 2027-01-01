"""Centralized paths and environment configuration for the Watch Dog AI backend."""

import os
from dotenv import load_dotenv

# Directory hierarchy:
#   ROOT_DIR/                  (workspace root: .env, frontend/, docs/)
#     backend/                 (BACKEND_DIR)
#       app/                   (APP_DIR)
#         core/config.py
#       data/                  (DATA_DIR: users.db, districts_cache.json)
#       logs/                  (LOGS_DIR: security_events.jsonl)
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.dirname(APP_DIR)
ROOT_DIR = os.path.dirname(BACKEND_DIR)

# Load root .env once before any service module reads os.getenv()
ENV_PATH = os.path.join(ROOT_DIR, ".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)
load_dotenv(override=True)

FRONTEND_DIR = os.path.join(ROOT_DIR, "frontend")
DATA_DIR = os.path.join(BACKEND_DIR, "data")
LOGS_DIR = os.path.join(BACKEND_DIR, "logs")
CONTENT_DOCS_DIR = os.path.join(APP_DIR, "static", "content_docs")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)

SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH") or os.path.join(DATA_DIR, "users.db")
DISTRICTS_CACHE_FILE = os.path.join(DATA_DIR, "districts_cache.json")
LEGAL_BG_PATH = os.path.join(FRONTEND_DIR, "assets", "legal_bg.png")

NODE_ENV = (os.getenv("NODE_ENV", "development") or "development").strip().lower()
IS_PROD_ENV = NODE_ENV in ("production", "prod")

_raw_origins = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:8000,http://127.0.0.1:8000,http://localhost:5173,http://127.0.0.1:5173",
)
ALLOWED_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]
if not IS_PROD_ENV:
    for _dev_origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
        if _dev_origin not in ALLOWED_ORIGINS:
            ALLOWED_ORIGINS.append(_dev_origin)

# Optional comma-separated bootstrap super-admin emails (primary authority is DB role='super_admin')
SUPER_ADMIN_EMAILS = frozenset(
    e.strip().lower()
    for e in (os.getenv("SUPER_ADMIN_EMAILS") or "").split(",")
    if e.strip()
)

