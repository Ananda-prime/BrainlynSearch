"""Configuration for the self-contained eCourts CNR Lookup Service."""

import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

SERVICE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("CNR_SERVICE_DATA_DIR", str(SERVICE_DIR / "data")))
DOCUMENTS_DIR = DATA_DIR / "documents"
LOGS_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "cnr_cases.db"

# Ensure storage directories exist
DATA_DIR.mkdir(parents=True, exist_ok=True)
DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Cache & Concurrency settings
CACHE_TTL_HOURS = int(os.getenv("CNR_CACHE_TTL_HOURS", "24"))
MAX_CONCURRENT_SCRAPES = int(os.getenv("CNR_MAX_CONCURRENT_SCRAPES", "2"))

# Optional API key (used if running standalone)
SERVICE_API_KEY = os.getenv("CNR_SERVICE_API_KEY", "").strip()

# eCourts Scraper settings
ECOURTS_URL = os.getenv("ECOURTS_URL", "https://services.ecourts.gov.in/ecourtindia_v6/")
MAX_CAPTCHA_ATTEMPTS = int(os.getenv("CNR_MAX_CAPTCHA_ATTEMPTS", "10"))
HEADLESS = os.getenv("CNR_SCRAPER_HEADLESS", "true").lower() in ("true", "1", "yes")

