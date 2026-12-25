"""
Bulk Ingestion Script: RBI Suit-Filed Credit Defaulters, All-Banks Wilful Defaulters & Tribunal Cases (NGT)
===========================================================================================================
Loads all Excel/TSV datasets from a source directory into PostgreSQL:
  1. lexisearch.credit_wilful_defaulters  (RBI/CIBIL ₹25L+ Suit-Filed + 2014-2025 All-Banks Wilful Defaulters)
  2. lexisearch.tribunal_cases            (National Green Tribunal & future NCLT/DRT/SAT/Consumer tribunals)

Usage:
  python backend/app/jobs/sync_defaulters_tribunals.py "C:\\Users\\Asus\\Downloads\\tribunal cases"
"""

import os
import sys
import re
import csv
import hashlib
import time
from typing import List, Tuple, Optional

import openpyxl
import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
load_dotenv(os.path.join(_ROOT, ".env"), override=True)
load_dotenv(override=True)

PG_URL = os.getenv("DATABASE_URL")
DEFAULT_FOLDER = r"C:\Users\Asus\Downloads\tribunal cases"


def _clean_str(val) -> str:
    if val is None:
        return ""
    s = re.sub(r"\s+", " ", str(val)).strip()
    if s in ("-", "--", "N/A", "NA", "NONE", "NULL", "0", "0.0"):
        return ""
    return s


def _clean_id(val) -> str:
    s = _clean_str(val).upper()
    if s in ("0", "00000000", "NA", "N/A", "NIL", "-"):
        return ""
    return s[:40]


def _parse_float(val) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2)
    s = re.sub(r"[^0-9.\-]", "", str(val).strip())
    if not s or s in (".", "-", "-."):
        return None
    try:
        return round(float(s), 2)
    except Exception:
        return None


def _hash_row(*parts: str) -> str:
    joined = "|".join((p or "").strip().upper() for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:32]


def ensure_schema_and_tables(conn):
    with conn.cursor() as cur:
        cur.execute("CREATE SCHEMA IF NOT EXISTS lexisearch;")
        try:
            cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
        except Exception as e:
            print(f"[Info] pg_trgm extension note: {e}")
            conn.rollback()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS lexisearch.credit_wilful_defaulters (
                record_hash TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                reporting_cycle TEXT,
                bank_name TEXT,
                branch_name TEXT,
                state TEXT,
                borrower_name TEXT NOT NULL,
                borrower_pan TEXT,
                borrower_address TEXT,
                outstanding_lakhs NUMERIC(14, 2),
                director_promoter_name TEXT,
                director_din TEXT,
                director_pan TEXT,
                guarantor_name TEXT,
                guarantor_cin TEXT,
                guarantor_pan TEXT,
                source_file TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS lexisearch.tribunal_cases (
                record_hash TEXT PRIMARY KEY,
                tribunal_name TEXT NOT NULL,
                zonal_bench TEXT,
                diary_number TEXT,
                case_number TEXT,
                location TEXT,
                party_name TEXT NOT NULL,
                filing_date TEXT,
                next_hearing_date TEXT,
                case_status TEXT,
                source_file TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        conn.commit()


def create_indexes(conn):
    print("[DB] Ensuring search indexes (pg_trgm GIN + B-tree)...")
    stmts = [
        "CREATE INDEX IF NOT EXISTS idx_cwd_borrower_trgm ON lexisearch.credit_wilful_defaulters USING GIN (LOWER(borrower_name) gin_trgm_ops);",
        "CREATE INDEX IF NOT EXISTS idx_cwd_director_trgm ON lexisearch.credit_wilful_defaulters USING GIN (LOWER(COALESCE(director_promoter_name, '')) gin_trgm_ops);",
        "CREATE INDEX IF NOT EXISTS idx_cwd_guarantor_trgm ON lexisearch.credit_wilful_defaulters USING GIN (LOWER(COALESCE(guarantor_name, '')) gin_trgm_ops);",
        "CREATE INDEX IF NOT EXISTS idx_cwd_bpan ON lexisearch.credit_wilful_defaulters (borrower_pan) WHERE borrower_pan <> '';",
        "CREATE INDEX IF NOT EXISTS idx_cwd_din ON lexisearch.credit_wilful_defaulters (director_din) WHERE director_din <> '';",
        "CREATE INDEX IF NOT EXISTS idx_cwd_dpan ON lexisearch.credit_wilful_defaulters (director_pan) WHERE director_pan <> '';",
        "CREATE INDEX IF NOT EXISTS idx_cwd_gcin ON lexisearch.credit_wilful_defaulters (guarantor_cin) WHERE guarantor_cin <> '';",
        "CREATE INDEX IF NOT EXISTS idx_cwd_state ON lexisearch.credit_wilful_defaulters (state);",
        "CREATE INDEX IF NOT EXISTS idx_cwd_category ON lexisearch.credit_wilful_defaulters (category);",
        "CREATE INDEX IF NOT EXISTS idx_trib_party_trgm ON lexisearch.tribunal_cases USING GIN (LOWER(party_name) gin_trgm_ops);",
        "CREATE INDEX IF NOT EXISTS idx_trib_caseno ON lexisearch.tribunal_cases (case_number);",
        "CREATE INDEX IF NOT EXISTS idx_trib_name ON lexisearch.tribunal_cases (tribunal_name);",
    ]
    with conn.cursor() as cur:
        for sql in stmts:
            try:
                cur.execute(sql)
                conn.commit()
            except Exception as e:
                print(f"[Index Warning] {e}")
                conn.rollback()


def flush_defaulters(conn, batch: List[Tuple]) -> int:
    if not batch:
        return 0
    # Deduplicate inside batch by record_hash (index 0)
    dedup = {}
    for row in batch:
        dedup[row[0]] = row
    rows = list(dedup.values())
    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO lexisearch.credit_wilful_defaulters (
                record_hash, category, reporting_cycle, bank_name, branch_name, state,
                borrower_name, borrower_pan, borrower_address, outstanding_lakhs,
                director_promoter_name, director_din, director_pan,
                guarantor_name, guarantor_cin, guarantor_pan, source_file
            ) VALUES %s
            ON CONFLICT (record_hash) DO NOTHING;
            """,
            rows,
            page_size=2000,
        )
    conn.commit()
    return len(rows)


def flush_tribunals(conn, batch: List[Tuple]) -> int:
    if not batch:
        return 0
    dedup = {row[0]: row for row in batch}
    rows = list(dedup.values())
    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO lexisearch.tribunal_cases (
                record_hash, tribunal_name, zonal_bench, diary_number,
                case_number, location, party_name, filing_date,
                next_hearing_date, case_status, source_file
            ) VALUES %s
            ON CONFLICT (record_hash) DO NOTHING;
            """,
            rows,
            page_size=1000,
        )
    conn.commit()
    return len(rows)


def ingest_sf25lac_xlsx(conn, fpath: str, fname: str) -> int:
    t0 = time.time()
    wb = openpyxl.load_workbook(fpath, read_only=True, data_only=True)
    total_sent = 0
    batch: List[Tuple] = []

    for sname in wb.sheetnames:
        ws = wb[sname]
        header_idx = {}
        for row in ws.iter_rows(values_only=True):
            if not row or not any(v is not None and str(v).strip() for v in row):
                continue
            # Detect header row
            if not header_idx:
                lower_cells = [str(v).strip().lower() if v is not None else "" for v in row]
                if "borrower name" in lower_cells and "member name" in lower_cells:
                    for idx, col in enumerate(lower_cells):
                        header_idx[col] = idx
                continue

            def _get(col_name: str):
                i = header_idx.get(col_name)
                return row[i] if (i is not None and i < len(row)) else None

            borrower = _clean_str(_get("borrower name"))
            if not borrower:
                continue

            cycle = _clean_str(_get("reporting cycle"))[:30]
            bank = _clean_str(_get("member name"))[:200]
            branch = _clean_str(_get("member branch"))[:160]
            state = _clean_str(_get("state")).title()[:80]
            b_pan = _clean_id(_get("borrower pan"))
            b_addr = _clean_str(_get("borrower address"))[:400]
            amt_lakhs = _parse_float(_get("outstanding amount(in lakhs)"))
            dir_name = _clean_str(_get("director/promoter name"))[:250]
            dir_din = _clean_id(_get("director/promoter din"))
            dir_pan = _clean_id(_get("director/promoter pan"))
            g_name = _clean_str(_get("guarantor name"))[:250]
            g_cin = _clean_id(_get("guarantor cin"))
            g_pan = _clean_id(_get("guarantor pan"))

            rhash = _hash_row("sf25", cycle, bank, borrower, dir_name, g_name, str(amt_lakhs or ""))
            batch.append((
                rhash, "suit_filed_25lac", cycle, bank, branch, state,
                borrower[:280], b_pan, b_addr, amt_lakhs,
                dir_name, dir_din, dir_pan, g_name, g_cin, g_pan, fname,
            ))

            if len(batch) >= 5000:
                total_sent += flush_defaulters(conn, batch)
                batch.clear()

    if batch:
        total_sent += flush_defaulters(conn, batch)
        batch.clear()
    wb.close()
    print(f"  [OK] {fname}: processed {total_sent:,} deduplicated rows in {time.time() - t0:.1f}s")
    return total_sent


def ingest_wilful_banks_xlsx(conn, fpath: str, fname: str) -> int:
    t0 = time.time()
    wb = openpyxl.load_workbook(fpath, read_only=True, data_only=True)
    total_sent = 0
    batch: List[Tuple] = []

    for sname in wb.sheetnames:
        ws = wb[sname]
        bank_name = sname.strip()
        as_on_date = ""
        name_col = None
        amt_col = None
        amt_is_crore = True
        row_num = 0

        for row in ws.iter_rows(values_only=True):
            row_num += 1
            if not row or not any(v is not None and str(v).strip() for v in row):
                continue

            first_cell = str(row[0]).strip() if row[0] is not None else ""
            lower_cells = [str(v).strip().lower() if v is not None else "" for v in row]

            if name_col is None:
                # Extract bank name & date from banner rows above header
                if row_num == 1 and first_cell and "defaulter" not in first_cell.lower():
                    bank_name = first_cell[:200]
                if "as on" in first_cell.lower():
                    as_on_date = first_cell[:60]

                # Detect header row (Defaulter Name / Borrower Name)
                for idx, col in enumerate(lower_cells):
                    if ("defaulter" in col or "borrower" in col or "party" in col or "name" == col) and name_col is None:
                        name_col = idx
                    elif "amount" in col or "outstanding" in col or "crore" in col or "lakh" in col:
                        amt_col = idx
                        if "lakh" in col or "lac" in col:
                            amt_is_crore = False
                        else:
                            amt_is_crore = True
                if name_col is not None and any(k in " ".join(lower_cells) for k in ("defaulter", "borrower", "amount", "outstanding")):
                    continue
                else:
                    name_col = None
                    amt_col = None
                    continue

            borrower = _clean_str(row[name_col] if name_col < len(row) else None)
            if not borrower or borrower.lower().startswith("total") or borrower.lower().startswith("grand total"):
                continue

            raw_amt = _parse_float(row[amt_col] if (amt_col is not None and amt_col < len(row)) else None)
            amt_lakhs = round(raw_amt * 100.0, 2) if (raw_amt is not None and amt_is_crore) else raw_amt

            rhash = _hash_row("wilful", bank_name, as_on_date, borrower, str(amt_lakhs or ""))
            batch.append((
                rhash, "wilful_defaulter_bank", as_on_date or "2014-2025", bank_name, "", "",
                borrower[:280], "", "", amt_lakhs,
                "", "", "", "", "", "", f"{fname} [{sname}]",
            ))

            if len(batch) >= 5000:
                total_sent += flush_defaulters(conn, batch)
                batch.clear()

    if batch:
        total_sent += flush_defaulters(conn, batch)
        batch.clear()
    wb.close()
    print(f"  [OK] {fname} ({len(wb.sheetnames)} bank sheets): processed {total_sent:,} deduplicated rows in {time.time() - t0:.1f}s")
    return total_sent


def ingest_ngt_tsv(conn, fpath: str, fname: str) -> int:
    t0 = time.time()
    batch: List[Tuple] = []
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            with open(fpath, "r", encoding=enc) as f:
                text = f.read()
            break
        except Exception:
            continue
    if not text:
        print(f"  [WARN] Could not decode {fname}")
        return 0

    reader = csv.DictReader(text.splitlines(), delimiter="\t")
    for row in reader:
        party = _clean_str(row.get("Party Name"))
        if not party:
            continue
        bench = _clean_str(row.get("Zonal Bench"))[:160]
        diary = _clean_str(row.get("Diary Number"))[:80]
        case_loc = _clean_str(row.get("Case Number/Location"))
        case_no = case_loc
        loc = ""
        if " / " in case_loc:
            parts = case_loc.rsplit(" / ", 1)
            case_no = parts[0].strip()
            loc = parts[1].strip()
        filing_dt = _clean_str(row.get("Filing Date"))[:40]
        next_dt = _clean_str(row.get("Next Hearing Date"))[:40]
        status = _clean_str(row.get("Case Status"))[:60]

        rhash = _hash_row("NGT", bench, diary, case_no, party)
        batch.append((
            rhash, "National Green Tribunal (NGT)", bench, diary,
            case_no[:160], loc[:120], party[:350], filing_dt, next_dt, status, fname,
        ))

    total_sent = flush_tribunals(conn, batch)
    print(f"  [OK] {fname}: processed {total_sent:,} NGT tribunal cases in {time.time() - t0:.1f}s")
    return total_sent


def main():
    folder = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_FOLDER
    if not os.path.isdir(folder):
        print(f"[ERROR] Folder not found: {folder}")
        sys.exit(1)
    if not PG_URL:
        print("[ERROR] DATABASE_URL not found in .env")
        sys.exit(1)

    print(f"[Sync] Connecting to PostgreSQL and scanning: {folder}")
    conn = psycopg2.connect(PG_URL, connect_timeout=15)
    try:
        ensure_schema_and_tables(conn)

        for fname in sorted(os.listdir(folder)):
            fpath = os.path.join(folder, fname)
            if not os.path.isfile(fpath):
                continue
            fl = fname.lower()
            if fl.endswith(".xls") and "green tribunal" in fl:
                ingest_ngt_tsv(conn, fpath, fname)
            elif fl.endswith(".xlsx") and "willful" in fl:
                ingest_wilful_banks_xlsx(conn, fpath, fname)
            elif fl.endswith(".xlsx"):
                ingest_sf25lac_xlsx(conn, fpath, fname)

        create_indexes(conn)

        with conn.cursor() as cur:
            cur.execute("SELECT category, COUNT(*) FROM lexisearch.credit_wilful_defaulters GROUP BY category ORDER BY category;")
            cwd_stats = cur.fetchall()
            cur.execute("SELECT COUNT(*) FROM lexisearch.tribunal_cases;")
            trib_cnt = cur.fetchone()[0]
        print("\n=== FINAL DATABASE COUNTS ===")
        for cat, cnt in cwd_stats:
            print(f"  lexisearch.credit_wilful_defaulters [{cat}]: {cnt:,}")
        print(f"  lexisearch.tribunal_cases [NGT]: {trib_cnt:,}")
        print("=============================")
    finally:
        conn.close()


if __name__ == "__main__":
    main()

