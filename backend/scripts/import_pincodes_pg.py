"""Import All-India Pincode CSV into PostgreSQL (`lexisearch.india_pincodes`).

Usage:
    python backend/scripts/import_pincodes_pg.py "C:\\Users\\Asus\\Downloads\\All_india_Pincode - criterionscreeners.csv"

Aggregates ~154k India Post office rows into ~19k unique 6-digit pincodes with:
  - pincode (PRIMARY KEY, 6 digits)
  - area (primary post office / locality, cleaned of H.O / S.O / B.O suffixes)
  - areas_list (comma-separated list of localities sharing that pincode, up to 12)
  - taluk
  - district (Title Case)
  - state (canonical Watch Dog AI state name)
"""

import csv
import io
import os
import re
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.dirname(_SCRIPT_DIR)
_ROOT_DIR = os.path.dirname(_BACKEND_DIR)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from dotenv import load_dotenv

load_dotenv(os.path.join(_ROOT_DIR, ".env"), override=True)

from app.core.state import CANONICAL_STATES_MAP
from app.db.postgres import get_pg_conn

_OFFICE_SUFFIX_RE = re.compile(r"\s+(?:H\.?O\.?|S\.?O\.?|B\.?O\.?|G\.?P\.?O\.?)$", re.IGNORECASE)

# Extra India Post -> Watch Dog AI state name normalizations
_EXTRA_STATE_MAP = {
    "orissa": "Odisha",
    "pondicherry": "Puducherry",
    "uttaranchal": "Uttarakhand",
    "jammuandkashmir": "Jammu and Kashmir",
    "andamanandnicobarislands": "Andaman and Nicobar Islands",
    "dadraandnagarhaveli": "Dadra and Nagar Haveli and Daman and Diu",
    "damananddiu": "Dadra and Nagar Haveli and Daman and Diu",
    "chattisgarh": "Chhattisgarh",
    "chhattisgarh": "Chhattisgarh",
    "nctofdelhi": "Delhi",
    "newdelhi": "Delhi",
}


def _normalize_state(raw_state: str) -> str:
    s = (raw_state or "").strip()
    if not s or s.upper() == "NA":
        return ""
    key = re.sub(r"[^a-z0-9]", "", s.lower())
    if key in _EXTRA_STATE_MAP:
        return _EXTRA_STATE_MAP[key]
    if key in CANONICAL_STATES_MAP:
        return CANONICAL_STATES_MAP[key]
    return s.title()


def _normalize_district(raw_dist: str) -> str:
    d = (raw_dist or "").strip()
    if not d or d.upper() == "NA":
        return ""
    d = re.sub(r"\s+", " ", d)
    return d.title() if d.isupper() or d.islower() else d


def _clean_area(raw_office: str) -> str:
    a = (raw_office or "").strip()
    if not a or a.upper() == "NA":
        return ""
    a = _OFFICE_SUFFIX_RE.sub("", a).strip()
    return a


def _office_priority(office_type: str) -> int:
    ot = (office_type or "").strip().upper()
    if "H.O" in ot or ot == "HO":
        return 3
    if "S.O" in ot or ot == "SO":
        return 2
    return 1


def import_pincodes(csv_path: str) -> int:
    if not os.path.isfile(csv_path):
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    by_pin: dict[str, dict] = {}
    total_csv_rows = 0

    with open(csv_path, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            total_csv_rows += 1
            pin = re.sub(r"\D", "", str(row.get("pincode") or row.get("Pincode") or "").strip())
            if len(pin) != 6:
                continue

            area = _clean_area(row.get("officename") or row.get("area") or "")
            office_type = str(row.get("officeType") or "")
            prio = _office_priority(office_type)
            taluk = str(row.get("Taluk") or row.get("taluk") or "").strip()
            if taluk.upper() == "NA":
                taluk = ""
            district = _normalize_district(row.get("Districtname") or row.get("district") or "")
            state = _normalize_state(row.get("statename") or row.get("state") or "")

            entry = by_pin.get(pin)
            if not entry:
                by_pin[pin] = {
                    "area": area,
                    "prio": prio,
                    "areas": [area] if area else [],
                    "taluk": taluk,
                    "district": district,
                    "state": state,
                }
            else:
                if area and area not in entry["areas"] and len(entry["areas"]) < 12:
                    entry["areas"].append(area)
                if prio > entry["prio"] and area:
                    entry["area"] = area
                    entry["prio"] = prio
                if not entry["taluk"] and taluk:
                    entry["taluk"] = taluk
                if not entry["district"] and district:
                    entry["district"] = district
                if not entry["state"] and state:
                    entry["state"] = state

    print(f"[PincodeImport] Parsed {total_csv_rows:,} CSV rows -> {len(by_pin):,} unique 6-digit pincodes.")

    with get_pg_conn() as conn:
        if conn is None:
            raise RuntimeError("Could not connect to PostgreSQL (check DATABASE_URL in .env).")
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS lexisearch;")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lexisearch.india_pincodes (
                    pincode VARCHAR(6) PRIMARY KEY,
                    area TEXT,
                    areas_list TEXT,
                    taluk TEXT,
                    district TEXT NOT NULL,
                    state TEXT NOT NULL
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_india_pincodes_state ON lexisearch.india_pincodes (state);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_india_pincodes_district ON lexisearch.india_pincodes (district);")

            # Use a staging temp table + COPY for ultra-fast upsert (<2s for 19k rows)
            cur.execute("""
                CREATE TEMP TABLE _tmp_pincodes (
                    pincode VARCHAR(6),
                    area TEXT,
                    areas_list TEXT,
                    taluk TEXT,
                    district TEXT,
                    state TEXT
                ) ON COMMIT DROP;
            """)

            tsv = io.StringIO()
            writer = csv.writer(tsv, delimiter="\t", lineterminator="\n")
            for pin, info in sorted(by_pin.items()):
                writer.writerow([
                    pin,
                    info["area"] or "",
                    ", ".join(info["areas"]),
                    info["taluk"] or "",
                    info["district"] or "",
                    info["state"] or "",
                ])
            tsv.seek(0)
            cur.copy_expert(
                "COPY _tmp_pincodes (pincode, area, areas_list, taluk, district, state) FROM STDIN WITH (FORMAT csv, DELIMITER E'\\t');",
                tsv,
            )
            cur.execute("""
                INSERT INTO lexisearch.india_pincodes (pincode, area, areas_list, taluk, district, state)
                SELECT pincode, area, areas_list, taluk, district, state FROM _tmp_pincodes
                ON CONFLICT (pincode) DO UPDATE SET
                    area = EXCLUDED.area,
                    areas_list = EXCLUDED.areas_list,
                    taluk = EXCLUDED.taluk,
                    district = EXCLUDED.district,
                    state = EXCLUDED.state;
            """)
            cur.execute("SELECT COUNT(*) FROM lexisearch.india_pincodes;")
            total_in_db = cur.fetchone()[0]
        conn.commit()
    print(f"[PincodeImport] Successfully loaded {total_in_db:,} pincodes into lexisearch.india_pincodes!")
    return total_in_db


if __name__ == "__main__":
    default_csv = r"C:\Users\Asus\Downloads\All_india_Pincode - criterionscreeners.csv"
    path = sys.argv[1] if len(sys.argv) > 1 else default_csv
    import_pincodes(path)

