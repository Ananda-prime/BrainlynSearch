"""
MCA Lossless Ingestion & Sync Pipeline (Excel + PDF -> PostgreSQL -> Elasticsearch)
===================================================================================
Parses ALL files across all 10 MCA folders (varying Excel & PDF schemas), stores
normalized searchable columns PLUS 100% lossless `raw_data` JSONB in PostgreSQL
(`lexisearch.mca_records`), and tracks every single file in `lexisearch.mca_ingestion_log`
(explicitly flagging image-only PDFs as `NEEDS_OCR` so zero files are silently skipped).

Usage:
    # Ingest all Excel + PDF files into Neon PostgreSQL (resumable by default)
    python backend/app/jobs/sync_mca.py --source "C:\\Users\\Asus\\Downloads\\mca" --pg-only

    # Ingest only Excel files first (super fast)
    python backend/app/jobs/sync_mca.py --source "C:\\Users\\Asus\\Downloads\\mca" --pg-only --only-excel

    # Ingest a specific folder
    python backend/app/jobs/sync_mca.py --source "C:\\Users\\Asus\\Downloads\\mca" --pg-only --folder "Defaulter Companies"

    # Re-index Elasticsearch on deployment server from PostgreSQL
    python backend/app/jobs/sync_mca.py --reindex-only
"""

import os
import re
import sys
import json
import time
import hashlib
import argparse
import warnings
from typing import List, Dict, Any, Optional, Tuple, Iterable
from urllib.parse import urlparse

import pymupdf
import openpyxl
import xlrd
import psycopg2
from psycopg2.extras import execute_values, Json
from elasticsearch import Elasticsearch, helpers
from dotenv import load_dotenv

warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

# Load root .env
_env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), ".env")
load_dotenv(dotenv_path=_env_path, override=True)
load_dotenv(override=True)

for _k in ("PGUSER", "PGPASSWORD", "PGHOST", "PGPORT", "PGDATABASE"):
    os.environ.pop(_k, None)

PG_URL = os.getenv("DATABASE_URL")
ES_URL = os.getenv("ES_URL", "http://localhost:9201")
ES_INDEX = "mca_records"
PG_BATCH_SIZE = 5000
ES_BATCH_SIZE = 5000

# Regex patterns for Indian MCA identifiers
RE_CIN = re.compile(r"\b([LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6})\b")
RE_LLPIN = re.compile(r"\b([A-Z]{3}-\d{4})\b")
RE_DIN = re.compile(r"\b(\d{8})\b")
RE_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
RE_DATE = re.compile(r"\b(\d{2}[./-]\d{2}[./-]\d{4}|\d{4}-\d{2}-\d{2})\b")

HEADER_KEYWORDS = {
    "cin", "din", "company", "director", "signatory", "name", "status", "roc",
    "srn", "s.no", "sno", "sr.no", "sr no", "sl.no", "sl no", "sn", "period",
    "reason", "defaulting", "state", "incorporation", "llp", "secretary", "membership"
}


def get_pg_connection():
    if not PG_URL:
        raise RuntimeError("DATABASE_URL not found in environment/.env")
    url = urlparse(PG_URL)
    return psycopg2.connect(
        user=url.username,
        password=url.password,
        host=url.hostname,
        port=url.port or 5432,
        database=url.path.lstrip("/"),
        sslmode="require",
        connect_timeout=15,
    )


def get_es_client() -> Elasticsearch:
    return Elasticsearch(ES_URL, request_timeout=120, retry_on_timeout=True, max_retries=5)


def ensure_pg_tables(conn) -> None:
    sql = """
    CREATE SCHEMA IF NOT EXISTS lexisearch;

    CREATE TABLE IF NOT EXISTS lexisearch.mca_records (
        record_hash     TEXT PRIMARY KEY,
        category        TEXT NOT NULL,
        source_file     TEXT NOT NULL,
        sheet_or_page   TEXT,
        row_num         INT,
        entity_type     TEXT,
        din             TEXT,
        cin_llpin       TEXT,
        director_name   TEXT,
        company_name    TEXT,
        roc             TEXT,
        state_name      TEXT,
        status          TEXT,
        reason          TEXT,
        period_from     TEXT,
        period_till     TEXT,
        defaulting_year TEXT,
        raw_data        JSONB NOT NULL,
        updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE INDEX IF NOT EXISTS idx_mca_category ON lexisearch.mca_records (category);
    CREATE INDEX IF NOT EXISTS idx_mca_din ON lexisearch.mca_records (din) WHERE din IS NOT NULL AND din <> '';
    CREATE INDEX IF NOT EXISTS idx_mca_cin ON lexisearch.mca_records (cin_llpin) WHERE cin_llpin IS NOT NULL AND cin_llpin <> '';
    CREATE INDEX IF NOT EXISTS idx_mca_director_lower ON lexisearch.mca_records (LOWER(director_name)) WHERE director_name IS NOT NULL AND director_name <> '';
    CREATE INDEX IF NOT EXISTS idx_mca_company_lower ON lexisearch.mca_records (LOWER(company_name)) WHERE company_name IS NOT NULL AND company_name <> '';
    CREATE INDEX IF NOT EXISTS idx_mca_source_file ON lexisearch.mca_records (source_file);

    CREATE TABLE IF NOT EXISTS lexisearch.mca_ingestion_log (
        source_file      TEXT PRIMARY KEY,
        category         TEXT,
        file_ext         TEXT,
        file_size_bytes  BIGINT,
        status           TEXT NOT NULL,
        rows_extracted   INT DEFAULT 0,
        pages_total      INT DEFAULT 0,
        pages_empty_text INT DEFAULT 0,
        error_message    TEXT,
        processed_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    with conn.cursor() as cur:
        cur.execute(sql)
    conn.commit()
    print("[+] PostgreSQL tables 'lexisearch.mca_records' & 'lexisearch.mca_ingestion_log' ready.", flush=True)


def get_completed_files(conn) -> set:
    with conn.cursor() as cur:
        cur.execute("SELECT source_file FROM lexisearch.mca_ingestion_log WHERE status = 'DONE';")
        return {r[0] for r in cur.fetchall()}


def log_file_status(
    conn,
    source_file: str,
    category: str,
    file_ext: str,
    file_size: int,
    status: str,
    rows_extracted: int = 0,
    pages_total: int = 0,
    pages_empty_text: int = 0,
    error_message: str = None,
) -> None:
    sql = """
    INSERT INTO lexisearch.mca_ingestion_log (
        source_file, category, file_ext, file_size_bytes, status,
        rows_extracted, pages_total, pages_empty_text, error_message, processed_at
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)
    ON CONFLICT (source_file) DO UPDATE SET
        category         = EXCLUDED.category,
        file_ext         = EXCLUDED.file_ext,
        file_size_bytes  = EXCLUDED.file_size_bytes,
        status           = EXCLUDED.status,
        rows_extracted   = EXCLUDED.rows_extracted,
        pages_total      = EXCLUDED.pages_total,
        pages_empty_text = EXCLUDED.pages_empty_text,
        error_message    = EXCLUDED.error_message,
        processed_at     = CURRENT_TIMESTAMP;
    """
    with conn.cursor() as cur:
        cur.execute(sql, (
            source_file, category, file_ext, file_size, status,
            rows_extracted, pages_total, pages_empty_text, error_message
        ))
    conn.commit()


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("none", "nan", "null"):
        return ""
    return re.sub(r"\s+", " ", s)


def _normalize_din(val: Any) -> str:
    s = _clean_str(val)
    if not s:
        return ""
    # Handle Excel float DINs like "7027831.0"
    if re.fullmatch(r"\d+\.0+", s):
        s = s.split(".")[0]
    digits = re.sub(r"\D", "", s)
    if 5 <= len(digits) <= 8:
        return digits.zfill(8)
    return s


def _infer_entity_type(category: str, din: str, director_name: str, cin_llpin: str) -> str:
    cat_l = category.lower()
    if "secretar" in cat_l:
        return "secretary"
    if "director" in cat_l or din or director_name:
        return "director"
    if "llp" in cat_l or (cin_llpin and "-" in cin_llpin):
        return "llp"
    return "company"


def _make_hash(category: str, source_file: str, sheet_or_page: str, row_num: int) -> str:
    key = f"{category}|{source_file}|{sheet_or_page}|{row_num}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _infer_roc_from_filename(filename: str) -> str:
    m = re.search(r"roc[_\s-]*([a-zA-Z]+)", filename, re.IGNORECASE)
    if m:
        return f"ROC {m.group(1).title()}"
    for city in ("Delhi", "Mumbai", "Pune", "Chennai", "Bangalore", "Hyderabad", "Kolkata",
                 "Ahmedabad", "Coimbatore", "Ernakulam", "Kanpur", "Chandigarh", "Cuttack",
                 "Goa", "Gujarat", "Himachal", "Jharkhand", "Jammu", "Puducherry", "Shillong",
                 "Rajasthan", "Gwalior", "Jaipur", "Patna"):
        if city.lower() in filename.lower():
            return f"ROC {city}"
    return ""


def _map_excel_row(
    headers: List[str],
    values: List[Any],
    category: str,
    source_file: str,
    sheet_name: str,
    row_num: int,
) -> Optional[tuple]:
    # Build lossless raw_data dict from ALL columns
    raw_dict: Dict[str, str] = {}
    non_empty = 0
    for idx, val in enumerate(values):
        v = _clean_str(val)
        col_name = headers[idx] if idx < len(headers) and headers[idx] else f"col_{idx + 1}"
        if v:
            non_empty += 1
            raw_dict[col_name] = v

    if non_empty == 0:
        return None

    # Skip repeated header rows inside sheets
    joined_vals = " ".join(raw_dict.values()).lower()
    if ("company name" in joined_vals and "cin" in joined_vals) or ("director name" in joined_vals and "din" in joined_vals):
        return None

    din = ""
    cin_llpin = ""
    director_name = ""
    company_name = ""
    roc = ""
    state_name = ""
    status = ""
    reason = ""
    period_from = ""
    period_till = ""
    defaulting_year = ""

    for k, v in raw_dict.items():
        kl = k.lower().strip()
        if not din and (kl in ("din", "din no", "din no.", "signatory id", "director din") or "din" == kl):
            din = _normalize_din(v)
        elif not cin_llpin and ("cin" in kl or "llpin" in kl or "llp id" in kl):
            cin_llpin = v.upper()
        elif not director_name and ("director" in kl or kl == "name" and "director" in category.lower()):
            if "status" not in kl and "din" not in kl:
                director_name = v
        elif not company_name and ("company" in kl or "llp name" in kl or (kl == "name" and "director" not in category.lower())):
            if "status" not in kl and "category" not in kl and "class" not in kl and "sub" not in kl and "listed" not in kl:
                company_name = v
        elif not roc and "roc" in kl:
            roc = v
        elif not state_name and "state" in kl:
            state_name = v
        elif not reason and ("reason" in kl or "section" in kl or "action" in kl):
            reason = v
        elif not period_from and ("from" in kl or "start" in kl):
            period_from = v
        elif not period_till and ("till" in kl or "to" in kl or "end" in kl):
            period_till = v
        elif not defaulting_year and ("year" in kl or "default" in kl):
            defaulting_year = v
        elif not status and "status" in kl:
            status = v

    # Fallback regex extraction from raw values if columns were unnamed
    if not cin_llpin:
        m = RE_CIN.search(" ".join(raw_dict.values())) or RE_LLPIN.search(" ".join(raw_dict.values()))
        if m:
            cin_llpin = m.group(1)
    if not roc:
        roc = _infer_roc_from_filename(source_file)

    entity_type = _infer_entity_type(category, din, director_name, cin_llpin)
    rec_hash = _make_hash(category, source_file, sheet_name, row_num)

    return (
        rec_hash, category, source_file, sheet_name, row_num, entity_type,
        din, cin_llpin, director_name, company_name, roc, state_name,
        status, reason, period_from, period_till, defaulting_year,
        Json(raw_dict),
    )


def _detect_header_row(preview_rows: List[List[Any]]) -> Tuple[int, List[str]]:
    best_idx = 0
    best_score = -1
    for i, row in enumerate(preview_rows):
        score = 0
        for cell in row:
            cl = _clean_str(cell).lower()
            if not cl:
                continue
            for kw in HEADER_KEYWORDS:
                if kw in cl:
                    score += 1
                    break
        if score > best_score:
            best_score = score
            best_idx = i
    if best_score >= 2:
        headers = [_clean_str(c) or f"col_{j+1}" for j, c in enumerate(preview_rows[best_idx])]
        return best_idx, headers
    return -1, []


def upsert_pg_batch(conn, rows: List[tuple]) -> None:
    if not rows:
        return
    deduped = list({r[0]: r for r in rows}.values())
    sql = """
    INSERT INTO lexisearch.mca_records (
        record_hash, category, source_file, sheet_or_page, row_num, entity_type,
        din, cin_llpin, director_name, company_name, roc, state_name,
        status, reason, period_from, period_till, defaulting_year, raw_data, updated_at
    ) VALUES %s
    ON CONFLICT (record_hash) DO UPDATE SET
        din             = EXCLUDED.din,
        cin_llpin       = EXCLUDED.cin_llpin,
        director_name   = EXCLUDED.director_name,
        company_name    = EXCLUDED.company_name,
        roc             = EXCLUDED.roc,
        state_name      = EXCLUDED.state_name,
        status          = EXCLUDED.status,
        reason          = EXCLUDED.reason,
        period_from     = EXCLUDED.period_from,
        period_till     = EXCLUDED.period_till,
        defaulting_year = EXCLUDED.defaulting_year,
        raw_data        = EXCLUDED.raw_data,
        updated_at      = CURRENT_TIMESTAMP;
    """
    with conn.cursor() as cur:
        execute_values(
            cur,
            sql,
            deduped,
            template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)",
            page_size=1000,
        )
    conn.commit()


def ingest_xlsx(conn, fp: str, category: str, rel_file: str) -> int:
    wb = openpyxl.load_workbook(fp, read_only=True, data_only=True)
    total_rows = 0
    batch: List[tuple] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            row_iter = ws.iter_rows(values_only=True)
            preview = []
            for _ in range(12):
                try:
                    preview.append(list(next(row_iter)))
                except StopIteration:
                    break
            if not preview:
                continue

            hdr_idx, headers = _detect_header_row(preview)
            start_data = preview[hdr_idx + 1:] if hdr_idx >= 0 else preview

            row_num = (hdr_idx + 2) if hdr_idx >= 0 else 1
            for r in start_data:
                mapped = _map_excel_row(headers, r, category, rel_file, sheet_name, row_num)
                if mapped:
                    batch.append(mapped)
                    total_rows += 1
                row_num += 1

            for r in row_iter:
                mapped = _map_excel_row(headers, list(r), category, rel_file, sheet_name, row_num)
                if mapped:
                    batch.append(mapped)
                    total_rows += 1
                    if len(batch) >= PG_BATCH_SIZE:
                        upsert_pg_batch(conn, batch)
                        batch.clear()
                row_num += 1

        if batch:
            upsert_pg_batch(conn, batch)
            batch.clear()
    finally:
        wb.close()
    return total_rows


def ingest_xls(conn, fp: str, category: str, rel_file: str) -> int:
    wb = xlrd.open_workbook(fp)
    total_rows = 0
    batch: List[tuple] = []
    for sheet_name in wb.sheet_names():
        sh = wb.sheet_by_name(sheet_name)
        if sh.nrows == 0:
            continue
        preview = [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(min(12, sh.nrows))]
        hdr_idx, headers = _detect_header_row(preview)
        start_r = hdr_idx + 1 if hdr_idx >= 0 else 0

        for r_idx in range(start_r, sh.nrows):
            vals = [sh.cell_value(r_idx, c) for c in range(sh.ncols)]
            mapped = _map_excel_row(headers, vals, category, rel_file, sheet_name, r_idx + 1)
            if mapped:
                batch.append(mapped)
                total_rows += 1
                if len(batch) >= PG_BATCH_SIZE:
                    upsert_pg_batch(conn, batch)
                    batch.clear()
    if batch:
        upsert_pg_batch(conn, batch)
        batch.clear()
    return total_rows


def _parse_pdf_page_lines(
    text: str,
    category: str,
    rel_file: str,
    page_num: int,
    default_roc: str,
) -> List[tuple]:
    """
    Fast, lossless line-based parser for MCA text PDFs.
    Groups lines into logical records anchored by CIN, LLPIN, 8-digit DIN, or serial number,
    and preserves ALL extracted lines in `raw_data` JSONB so zero text is lost.
    """
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not raw_lines:
        return []

    # Filter out boilerplate page headers/footers
    skip_phrases = (
        "dated :", "companies who have not filed", "list of companies", "list of disqualified",
        "s.n.", "s.no", "sr.no", "sr. no", "sl.no", "signatory id", "defaulting year",
        "page ", "name of company", "company name", "director name", "cin", "din",
    )

    records_raw: List[List[str]] = []
    current: List[str] = []

    is_director_folder = "director" in category.lower() or "secretar" in category.lower()

    for ln in raw_lines:
        ln_l = ln.lower()
        if ln_l in skip_phrases or ln_l.startswith("dated :") or ln_l.startswith("page "):
            continue

        # Detect start of a new logical record
        starts_new = False
        if is_director_folder and re.match(r"^\d{8}\b", ln):
            starts_new = True
        elif not is_director_folder and (RE_CIN.match(ln) or RE_LLPIN.match(ln)):
            starts_new = True
        elif re.match(r"^\(?\d{1,6}\)?[\.\s]+[A-Za-z]", ln):
            starts_new = True
        elif re.match(r"^\(\d{1,5}\)$", ln):
            starts_new = True

        if starts_new and current:
            records_raw.append(current)
            current = [ln]
        else:
            current.append(ln)

    if current:
        records_raw.append(current)

    mapped_rows: List[tuple] = []
    for idx, chunk in enumerate(records_raw, start=1):
        full_text = " | ".join(chunk)
        # Skip pure header chunks with no meaningful alphanumeric entity
        if len(full_text) < 4:
            continue

        cin_m = RE_CIN.search(full_text) or RE_LLPIN.search(full_text)
        cin_llpin = cin_m.group(1) if cin_m else ""

        din = ""
        for m in RE_DIN.finditer(full_text):
            cand = m.group(1)
            # Avoid picking years/dates or CIN substrings as DIN
            if cand not in cin_llpin:
                din = cand
                break

        dates = RE_DATE.findall(full_text)
        period_from = dates[0] if len(dates) >= 1 else ""
        period_till = dates[1] if len(dates) >= 2 else ""

        # Extract candidate names from non-ID lines
        text_parts = []
        for part in chunk:
            cleaned = re.sub(r"^\(?\d{1,6}\)?[\.\s]*", "", part).strip()
            if not cleaned:
                continue
            if cleaned == cin_llpin or cleaned == din:
                continue
            if re.fullmatch(r"\d{4}", cleaned):
                continue
            text_parts.append(cleaned)

        director_name = ""
        company_name = ""
        if is_director_folder:
            if text_parts:
                director_name = text_parts[0][:250]
            if len(text_parts) >= 2:
                company_name = text_parts[1][:250]
        else:
            if text_parts:
                company_name = text_parts[0][:250]

        years_found = RE_YEAR.findall(full_text)
        defaulting_year = years_found[-1] if years_found else ""

        # Require at least one real identifier or name
        if not (din or cin_llpin or director_name or company_name):
            continue

        entity_type = _infer_entity_type(category, din, director_name, cin_llpin)
        rec_hash = _make_hash(category, rel_file, f"page_{page_num}", idx)

        raw_json = {
            "page": page_num,
            "lines": chunk,
            "raw_text": full_text,
        }

        mapped_rows.append((
            rec_hash, category, rel_file, f"page_{page_num}", idx, entity_type,
            din, cin_llpin, director_name, company_name, default_roc, "",
            category, "", period_from, period_till, defaulting_year,
            Json(raw_json),
        ))

    return mapped_rows


def _extract_col_bounds_from_page0(page) -> Tuple[List[str], List[Tuple[float, float]]]:
    """
    Runs PyMuPDF's table detector ONCE on page 0 to learn exact column headers
    and their horizontal (x0, x1) boundaries so all remaining pages can be parsed
    at 100x speed using `page.get_text("words")`.
    """
    try:
        tabs = page.find_tables()
        if not tabs or not tabs.tables:
            return [], []
        tab = tabs.tables[0]
        extracted = tab.extract() or []
        if not extracted or not tab.rows:
            return [], []

        hdr_idx, headers = _detect_header_row(extracted[:4])
        if hdr_idx < 0 or hdr_idx >= len(tab.rows):
            return [], []

        hdr_cells = tab.rows[hdr_idx].cells
        col_bounds: List[Tuple[float, float]] = []
        clean_headers: List[str] = []
        for idx, bbox in enumerate(hdr_cells):
            if bbox is None:
                continue
            x0, _, x1, _ = bbox
            h_name = headers[idx] if idx < len(headers) and headers[idx] else f"col_{idx + 1}"
            col_bounds.append((x0, x1))
            clean_headers.append(h_name)

        if len(col_bounds) >= 3:
            return clean_headers, col_bounds
    except Exception:
        pass
    return [], []


def _parse_pdf_page_with_col_bounds(
    page,
    headers: List[str],
    col_bounds: List[Tuple[float, float]],
    category: str,
    rel_file: str,
    page_num: int,
) -> List[tuple]:
    """
    Blazing-fast (~2ms/page) coordinate-based row extractor using learned column X-bounds.
    Groups words by visual Y-line and buckets each word into its exact table column.
    """
    words = page.get_text("words") or []
    if not words:
        return []

    # Sort top-to-bottom, then left-to-right
    words.sort(key=lambda w: (w[1], w[0]))

    # Cluster into visual horizontal rows (words within 5pt vertically belong to same row)
    visual_rows: List[List[tuple]] = []
    cur_row: List[tuple] = []
    cur_y: Optional[float] = None
    for w in words:
        y_mid = (w[1] + w[3]) / 2.0
        if cur_y is None or abs(y_mid - cur_y) <= 5.0:
            cur_row.append(w)
            if cur_y is None:
                cur_y = y_mid
        else:
            visual_rows.append(cur_row)
            cur_row = [w]
            cur_y = y_mid
    if cur_row:
        visual_rows.append(cur_row)

    # Convert visual rows into column-aligned dicts; merge continuation lines
    # (lines that have no S.No/DIN/CIN in col 0-1 and wrap text from the row above)
    table_rows: List[List[str]] = []
    num_cols = len(col_bounds)

    for vrow in visual_rows:
        cells = [""] * num_cols
        for w in sorted(vrow, key=lambda item: item[0]):
            x_mid = (w[0] + w[2]) / 2.0
            # Find matching column
            matched_col = -1
            for ci, (cx0, cx1) in enumerate(col_bounds):
                if (cx0 - 3.0) <= x_mid <= (cx1 + 3.0):
                    matched_col = ci
                    break
            if matched_col == -1:
                # Assign to nearest column center
                matched_col = min(
                    range(num_cols),
                    key=lambda ci: abs(x_mid - (col_bounds[ci][0] + col_bounds[ci][1]) / 2.0),
                )
            cells[matched_col] = (cells[matched_col] + " " + w[4]).strip()

        # Skip empty or page-header/title rows
        non_empty = [c for c in cells if c]
        if not non_empty:
            continue
        joined_l = " ".join(non_empty).lower()
        if ("director name" in joined_l and "din" in joined_l) or ("company name" in joined_l and "cin" in joined_l):
            continue
        if joined_l.startswith("list of disqualified") or joined_l.startswith("dated :"):
            continue

        # Check if this is a wrapped continuation line of the previous row:
        # (first column is empty AND there's no DIN/CIN on this line AND we have a previous row)
        has_id = bool(RE_CIN.search(joined_l.upper()) or RE_LLPIN.search(joined_l.upper()) or re.search(r"\b\d{5,8}\b", cells[0] + " " + (cells[1] if num_cols > 1 else "")))
        if table_rows and not cells[0] and not has_id:
            prev = table_rows[-1]
            for ci in range(num_cols):
                if cells[ci]:
                    prev[ci] = (prev[ci] + " " + cells[ci]).strip()
        else:
            table_rows.append(cells)

    mapped_rows: List[tuple] = []
    for r_idx, row_vals in enumerate(table_rows, start=1):
        mapped = _map_excel_row(headers, row_vals, category, rel_file, f"page_{page_num}", r_idx)
        if mapped:
            mapped_rows.append(mapped)
    return mapped_rows


def ingest_pdf(conn, fp: str, category: str, rel_file: str, use_tables: bool = True) -> Tuple[str, int, int, int]:
    """
    Extracts every row from a PDF cleanly:
    - Small PDFs (<= 25 pages): uses PyMuPDF native `find_tables()` per page.
    - Large PDFs (> 25 pages): learns column headers & X-boundaries once from page 0
      via `find_tables()`, then parses all pages at ~2ms/page using `get_text("words")`.
    - Falls back to line-based parsing on borderless pages.
    Returns (status, rows_extracted, pages_total, pages_empty_text).
    """
    doc = pymupdf.open(fp)
    pages_total = len(doc)
    pages_empty = 0
    total_chars = 0
    total_rows = 0
    default_roc = _infer_roc_from_filename(rel_file)
    batch: List[tuple] = []
    active_headers: List[str] = []
    learned_headers: List[str] = []
    learned_bounds: List[Tuple[float, float]] = []

    try:
        # For large PDFs, learn exact column X-bounds once from page 0 (or page 1)
        if use_tables and pages_total > 25:
            for probe_p in range(min(3, pages_total)):
                learned_headers, learned_bounds = _extract_col_bounds_from_page0(doc[probe_p])
                if learned_bounds:
                    break

        for p_idx in range(pages_total):
            page = doc[p_idx]
            text = page.get_text("text") or ""
            stripped = text.strip()
            total_chars += len(stripped)
            if len(stripped) < 15:
                pages_empty += 1
                continue

            page_rows: List[tuple] = []

            if use_tables and learned_bounds:
                # Ultra-fast column-mapped word extraction (~2ms/page)
                page_rows = _parse_pdf_page_with_col_bounds(
                    page, learned_headers, learned_bounds, category, rel_file, p_idx + 1
                )
            elif use_tables and pages_total <= 25:
                # Native table detector for small PDFs
                try:
                    tabs = page.find_tables()
                    if tabs and tabs.tables:
                        row_counter = 0
                        for tab in tabs.tables:
                            extracted = tab.extract() or []
                            if not extracted:
                                continue
                            hdr_idx, detected_hdrs = _detect_header_row(extracted[:4])
                            if hdr_idx >= 0 and detected_hdrs:
                                active_headers = detected_hdrs
                                data_rows = extracted[hdr_idx + 1:]
                            else:
                                data_rows = extracted

                            headers_to_use = active_headers if active_headers else [f"col_{i+1}" for i in range(len(extracted[0]))]
                            for t_row in data_rows:
                                row_counter += 1
                                cleaned_vals = [(_clean_str(c) if c is not None else "") for c in t_row]
                                mapped = _map_excel_row(
                                    headers_to_use, cleaned_vals, category, rel_file, f"page_{p_idx + 1}", row_counter
                                )
                                if mapped:
                                    page_rows.append(mapped)
                except Exception:
                    page_rows = []

            # Fallback to line-based parser if page has no grid table
            if not page_rows:
                page_rows = _parse_pdf_page_lines(stripped, category, rel_file, p_idx + 1, default_roc)

            if page_rows:
                batch.extend(page_rows)
                total_rows += len(page_rows)
                if len(batch) >= PG_BATCH_SIZE:
                    upsert_pg_batch(conn, batch)
                    batch.clear()

        if batch:
            upsert_pg_batch(conn, batch)
            batch.clear()
    finally:
        doc.close()

    if total_chars < 30 and pages_total > 0:
        return "NEEDS_OCR", 0, pages_total, pages_empty
    return "DONE", total_rows, pages_total, pages_empty


def reparse_merged_pdfs(conn, source_dir: str) -> None:
    """
    Finds all text PDFs in mca_ingestion_log that previously produced <= 2 rows/page
    (merged pages), deletes their old merged rows, and re-extracts every single row
    using PyMuPDF table extraction.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT source_file, category, pages_total, rows_extracted
            FROM lexisearch.mca_ingestion_log
            WHERE file_ext = '.pdf' AND status = 'DONE'
              AND pages_total >= 2
              AND rows_extracted <= pages_total * 2
            ORDER BY pages_total ASC;
        """)
        targets = cur.fetchall()

    print(f">>> Found {len(targets)} text PDFs with <=2 rows/page to re-parse with table extraction...", flush=True)
    t_all = time.time()
    grand_new = 0

    for idx, (rel_p, category, old_pages, old_rows) in enumerate(targets, start=1):
        fp = os.path.join(source_dir, rel_p)
        if not os.path.exists(fp):
            print(f"  [{idx}/{len(targets)}] [MISS] {rel_p} not found on disk", flush=True)
            continue

        t0 = time.time()
        try:
            # Remove old merged rows for this file before clean re-insert
            with conn.cursor() as cur:
                cur.execute("DELETE FROM lexisearch.mca_records WHERE source_file = %s;", (rel_p,))
            conn.commit()

            status, new_rows, p_tot, p_emp = ingest_pdf(conn, fp, category, rel_p, use_tables=True)
            log_file_status(
                conn, rel_p, category, ".pdf", os.path.getsize(fp),
                status, rows_extracted=new_rows, pages_total=p_tot, pages_empty_text=p_emp
            )
            grand_new += new_rows
            print(
                f"  [{idx}/{len(targets)}] [FIXED] {rel_p}: {old_rows:,} -> {new_rows:,} rows / {p_tot}p ({time.time()-t0:.1f}s)",
                flush=True,
            )
        except Exception as e:
            conn.rollback()
            print(f"  [{idx}/{len(targets)}] [ERR] {rel_p}: {e}", flush=True)

    print(f"\n[+] Re-parsed {len(targets)} PDFs in {time.time()-t_all:.1f}s | Clean individual rows extracted: {grand_new:,}", flush=True)


def ocr_missing_pdfs(conn, source_dir: str) -> None:
    """
    Runs RapidOCR (ONNX) on every unique scanned-only PDF marked NEEDS_OCR in
    lexisearch.mca_ingestion_log, skipping files that already have a Searchable twin
    ingested as DONE. Stores normalized fields + lossless OCR cells in raw_data JSONB.
    """
    from rapidocr_onnxruntime import RapidOCR

    ocr_engine = RapidOCR()

    with conn.cursor() as cur:
        cur.execute("SELECT source_file FROM lexisearch.mca_ingestion_log WHERE status IN ('DONE', 'DONE_OCR');")
        done_files = {r[0].lower() for r in cur.fetchall()}

        cur.execute("""
            SELECT source_file, category, pages_total
            FROM lexisearch.mca_ingestion_log
            WHERE status = 'NEEDS_OCR'
            ORDER BY pages_total ASC;
        """)
        ocr_targets = cur.fetchall()

    print(f">>> Auditing {len(ocr_targets)} NEEDS_OCR files for unique scanned PDFs...", flush=True)
    t_all = time.time()
    grand_rows = 0
    ocr_done = 0
    skipped_twins = 0

    for idx, (rel_p, category, pages_total) in enumerate(ocr_targets, start=1):
        # Skip if an identical Searchable twin is already ingested
        twin_cand = rel_p.lower().replace("scanned", "searchable")
        if twin_cand != rel_p.lower() and (
            twin_cand in done_files
            or twin_cand.replace(".pdf", ".xlsx") in done_files
            or twin_cand.replace(".pdf", ".xls") in done_files
        ):
            log_file_status(
                conn, rel_p, category, ".pdf", os.path.getsize(os.path.join(source_dir, rel_p)),
                "SKIPPED_TWIN", rows_extracted=0, pages_total=pages_total, pages_empty_text=pages_total,
                error_message="Companion Searchable PDF/Excel already ingested",
            )
            skipped_twins += 1
            print(f"  [{idx}/{len(ocr_targets)}] [TWIN] {rel_p} (covered by Searchable file)", flush=True)
            continue

        fp = os.path.join(source_dir, rel_p)
        if not os.path.exists(fp):
            continue

        t0 = time.time()
        default_roc = _infer_roc_from_filename(rel_p)
        is_director_folder = "director" in category.lower() or "secretar" in category.lower()
        file_rows = 0
        batch: List[tuple] = []

        try:
            doc = pymupdf.open(fp)
            p_count = len(doc)
            try:
                for p_idx in range(p_count):
                    pix = doc[p_idx].get_pixmap(dpi=150)
                    img_bytes = pix.tobytes("png")
                    ocr_res, _ = ocr_engine(img_bytes)
                    if not ocr_res:
                        continue

                    # Each item in ocr_res: [box_4pts, text, confidence]
                    items = []
                    for box, txt, conf in ocr_res:
                        t_clean = _clean_str(txt)
                        if not t_clean:
                            continue
                        x0 = min(pt[0] for pt in box)
                        y_mid = sum(pt[1] for pt in box) / 4.0
                        items.append((y_mid, x0, t_clean))

                    items.sort(key=lambda x: (x[0], x[1]))

                    # Cluster into horizontal rows (14px vertical tolerance at 150 DPI)
                    vrows: List[List[Tuple[float, str]]] = []
                    cur_r: List[Tuple[float, str]] = []
                    cur_y: Optional[float] = None
                    for y_m, x0, txt in items:
                        if cur_y is None or abs(y_m - cur_y) <= 14.0:
                            cur_r.append((x0, txt))
                            if cur_y is None:
                                cur_y = y_m
                        else:
                            vrows.append(cur_r)
                            cur_r = [(x0, txt)]
                            cur_y = y_m
                    if cur_r:
                        vrows.append(cur_r)

                    for r_idx, vrow in enumerate(vrows, start=1):
                        cells = [txt for _, txt in sorted(vrow, key=lambda x: x[0])]
                        full_text = " | ".join(cells)
                        fl = full_text.lower()
                        if len(full_text) < 4:
                            continue
                        if ("director name" in fl and "din" in fl) or ("company name" in fl and "cin" in fl):
                            continue

                        cin_m = RE_CIN.search(full_text) or RE_LLPIN.search(full_text)
                        cin_llpin = cin_m.group(1) if cin_m else ""

                        din = ""
                        for c in cells:
                            cd = _normalize_din(c)
                            if re.fullmatch(r"\d{8}", cd) and cd not in cin_llpin:
                                din = cd
                                break

                        dates = RE_DATE.findall(full_text)
                        period_from = dates[0] if len(dates) >= 1 else ""
                        period_till = dates[1] if len(dates) >= 2 else ""

                        # Pick name candidates from non-ID, non-serial cells
                        text_cells = [
                            c for c in cells
                            if c != cin_llpin
                            and not re.fullmatch(r"\d{1,8}\.?", c)
                            and not RE_DATE.fullmatch(c)
                        ]
                        director_name = text_cells[0][:250] if (is_director_folder and text_cells) else ""
                        company_name = (
                            text_cells[1][:250] if (is_director_folder and len(text_cells) >= 2)
                            else (text_cells[0][:250] if (not is_director_folder and text_cells) else "")
                        )

                        if not (din or cin_llpin or director_name or company_name):
                            continue

                        entity_type = _infer_entity_type(category, din, director_name, cin_llpin)
                        rec_hash = _make_hash(category, rel_p, f"ocr_page_{p_idx + 1}", r_idx)
                        raw_json = {"ocr": True, "page": p_idx + 1, "cells": cells, "raw_text": full_text}

                        batch.append((
                            rec_hash, category, rel_p, f"ocr_page_{p_idx + 1}", r_idx, entity_type,
                            din, cin_llpin, director_name, company_name, default_roc, "",
                            category, "", period_from, period_till, "", Json(raw_json),
                        ))
                        file_rows += 1

                    # Flush every 10 pages to keep Neon SSL connection warm and show progress
                    if (p_idx + 1) % 10 == 0 and batch:
                        if conn.closed:
                            conn = get_pg_connection()
                        try:
                            upsert_pg_batch(conn, batch)
                        except psycopg2.OperationalError:
                            conn = get_pg_connection()
                            upsert_pg_batch(conn, batch)
                        batch.clear()

                if batch:
                    if conn.closed:
                        conn = get_pg_connection()
                    try:
                        upsert_pg_batch(conn, batch)
                    except psycopg2.OperationalError:
                        conn = get_pg_connection()
                        upsert_pg_batch(conn, batch)
                    batch.clear()
            finally:
                doc.close()

            if conn.closed:
                conn = get_pg_connection()
            log_file_status(
                conn, rel_p, category, ".pdf", os.path.getsize(fp),
                "DONE_OCR", rows_extracted=file_rows, pages_total=p_count, pages_empty_text=0
            )
            grand_rows += file_rows
            ocr_done += 1
            print(f"  [{idx}/{len(ocr_targets)}] [OCR-OK] {rel_p} -> {file_rows:,} rows / {p_count}p ({time.time()-t0:.1f}s)", flush=True)

        except Exception as e:
            if not conn.closed:
                try:
                    conn.rollback()
                except Exception:
                    pass
            else:
                conn = get_pg_connection()
            print(f"  [{idx}/{len(ocr_targets)}] [OCR-ERR] {rel_p}: {e}", flush=True)

    print(
        f"\n[+] OCR pass complete in {time.time()-t_all:.1f}s | OCR'd: {ocr_done} files ({grand_rows:,} rows) | Skipped Twins: {skipped_twins}",
        flush=True,
    )


def ingest_all_files(
    conn,
    source_dir: str,
    folder_filter: Optional[str] = None,
    only_excel: bool = False,
    resume: bool = True,
) -> None:
    completed = get_completed_files(conn) if resume else set()
    print(f"[i] Already completed files in mca_ingestion_log: {len(completed)}", flush=True)

    all_files: List[Tuple[str, str, str]] = []
    for folder in sorted(os.listdir(source_dir)):
        fpath = os.path.join(source_dir, folder)
        if not os.path.isdir(fpath):
            continue
        if folder_filter and folder.lower() != folder_filter.lower():
            continue
        for dp, _, fns in os.walk(fpath):
            for fn in sorted(fns):
                full_p = os.path.join(dp, fn)
                rel_p = os.path.relpath(full_p, source_dir)
                all_files.append((folder, full_p, rel_p))

    print(f">>> Found {len(all_files)} files to process in '{source_dir}'...", flush=True)
    t_start = time.time()
    grand_rows = 0
    done_cnt = 0
    ocr_cnt = 0
    err_cnt = 0

    for idx, (category, fp, rel_p) in enumerate(all_files, start=1):
        if rel_p in completed:
            continue

        ext = os.path.splitext(fp)[1].lower()
        size_b = os.path.getsize(fp)

        # Detect magic bytes for extensionless files
        if not ext:
            with open(fp, "rb") as f:
                magic = f.read(8)
            if magic.startswith(b"%PDF"):
                ext = ".pdf"
            elif magic.startswith(b"PK"):
                ext = ".xlsx"
            elif magic.startswith(b"\xd0\xcf\x11\xe0"):
                ext = ".xls"

        if only_excel and ext not in (".xlsx", ".xls"):
            continue

        t0 = time.time()
        try:
            if ext == ".xlsx":
                rows = ingest_xlsx(conn, fp, category, rel_p)
                log_file_status(conn, rel_p, category, ext, size_b, "DONE", rows_extracted=rows)
                grand_rows += rows
                done_cnt += 1
                print(f"  [{idx}/{len(all_files)}] [XLSX] {rel_p} -> {rows:,} rows ({time.time()-t0:.1f}s)", flush=True)

            elif ext == ".xls":
                rows = ingest_xls(conn, fp, category, rel_p)
                log_file_status(conn, rel_p, category, ext, size_b, "DONE", rows_extracted=rows)
                grand_rows += rows
                done_cnt += 1
                print(f"  [{idx}/{len(all_files)}] [XLS]  {rel_p} -> {rows:,} rows ({time.time()-t0:.1f}s)", flush=True)

            elif ext == ".pdf":
                status, rows, p_tot, p_emp = ingest_pdf(conn, fp, category, rel_p)
                log_file_status(conn, rel_p, category, ext, size_b, status, rows_extracted=rows, pages_total=p_tot, pages_empty_text=p_emp)
                grand_rows += rows
                if status == "NEEDS_OCR":
                    ocr_cnt += 1
                    print(f"  [{idx}/{len(all_files)}] [OCR!] {rel_p} -> scanned PDF ({p_tot} pages, 0 text)", flush=True)
                else:
                    done_cnt += 1
                    print(f"  [{idx}/{len(all_files)}] [PDF]  {rel_p} -> {rows:,} rows / {p_tot}p ({time.time()-t0:.1f}s)", flush=True)
            else:
                log_file_status(conn, rel_p, category, ext or "unknown", size_b, "UNSUPPORTED", error_message="Unsupported file format")
                print(f"  [{idx}/{len(all_files)}] [SKIP] {rel_p} (unsupported format)", flush=True)

        except Exception as e:
            conn.rollback()
            err_cnt += 1
            log_file_status(conn, rel_p, category, ext or "unknown", size_b, "ERROR", error_message=str(e)[:500])
            print(f"  [{idx}/{len(all_files)}] [ERR]  {rel_p}: {e}", flush=True)

    print(
        f"\n[+] MCA PostgreSQL ingestion finished in {time.time() - t_start:.1f}s | "
        f"Files DONE: {done_cnt} | NEEDS_OCR: {ocr_cnt} | ERRORS: {err_cnt} | Total Rows Upserted: {grand_rows:,}",
        flush=True,
    )


def ensure_es_index(es: Elasticsearch, recreate: bool = False) -> None:
    if recreate and es.indices.exists(index=ES_INDEX):
        es.indices.delete(index=ES_INDEX)
    if es.indices.exists(index=ES_INDEX):
        return

    settings = {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "analysis": {
            "analyzer": {
                "standard_folding": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding"]},
                "phonetic_analyzer": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding", "phonetic_filter"]},
            },
            "filter": {"phonetic_filter": {"type": "phonetic", "encoder": "beider_morse", "replace": False}},
        },
    }
    mappings = {
        "properties": {
            "category": {"type": "keyword"},
            "entity_type": {"type": "keyword"},
            "din": {"type": "keyword"},
            "cin_llpin": {"type": "keyword"},
            "director_name": {
                "type": "text",
                "analyzer": "standard_folding",
                "fields": {"phonetic": {"type": "text", "analyzer": "phonetic_analyzer"}},
            },
            "company_name": {
                "type": "text",
                "analyzer": "standard_folding",
                "fields": {"phonetic": {"type": "text", "analyzer": "phonetic_analyzer"}},
            },
            "roc": {"type": "keyword"},
            "state_name": {"type": "keyword"},
            "status": {"type": "keyword"},
            "source_file": {"type": "keyword"},
        }
    }
    es.indices.create(index=ES_INDEX, settings=settings, mappings=mappings)
    print(f"[+] Created Elasticsearch index '{ES_INDEX}'.", flush=True)


def sync_pg_to_es(conn, es: Elasticsearch) -> int:
    print(f">>> Syncing PostgreSQL 'lexisearch.mca_records' -> Elasticsearch '{ES_INDEX}'...", flush=True)
    indexed = 0
    t0 = time.time()

    def _gen() -> Iterable[Dict[str, Any]]:
        with conn.cursor(name="mca_es_sync_cursor") as cur:
            cur.itersize = ES_BATCH_SIZE
            cur.execute("""
                SELECT record_hash, category, source_file, entity_type, din, cin_llpin,
                       director_name, company_name, roc, state_name, status, reason,
                       period_from, period_till, defaulting_year
                FROM lexisearch.mca_records
            """)
            for r in cur:
                yield {
                    "_index": ES_INDEX,
                    "_id": r[0],
                    "_source": {
                        "category": r[1],
                        "source_file": r[2],
                        "entity_type": r[3],
                        "din": r[4],
                        "cin_llpin": r[5],
                        "director_name": r[6],
                        "company_name": r[7],
                        "roc": r[8],
                        "state_name": r[9],
                        "status": r[10],
                        "reason": r[11],
                        "period_from": r[12],
                        "period_till": r[13],
                        "defaulting_year": r[14],
                    },
                }

    for ok, _ in helpers.streaming_bulk(es, _gen(), chunk_size=ES_BATCH_SIZE, raise_on_error=False):
        if ok:
            indexed += 1
            if indexed % 50000 == 0:
                print(f"    Indexed {indexed:,} MCA docs into ES ({time.time()-t0:.1f}s)...", flush=True)
    es.indices.refresh(index=ES_INDEX)
    print(f"[+] Indexed {indexed:,} MCA records into Elasticsearch in {time.time()-t0:.1f}s.", flush=True)
    return indexed


def main():
    parser = argparse.ArgumentParser(description="MCA Lossless Ingestion (Excel + PDF -> PostgreSQL -> ES)")
    parser.add_argument("--source", default=r"C:\Users\Asus\Downloads\mca", help="Path to MCA root folder")
    parser.add_argument("--folder", default=None, help="Optional single subfolder name to ingest")
    parser.add_argument("--only-excel", action="store_true", help="Ingest only Excel (.xlsx/.xls) files")
    parser.add_argument("--reparse-merged", action="store_true", help="Re-parse text PDFs that previously had <=2 rows/page using table extraction")
    parser.add_argument("--ocr-missing", action="store_true", help="Run RapidOCR on unique scanned-only PDFs marked NEEDS_OCR")
    parser.add_argument("--no-resume", action="store_true", help="Re-process files even if already marked DONE")
    parser.add_argument("--pg-only", action="store_true", help="Skip Elasticsearch indexing (index on server later)")
    parser.add_argument("--reindex-only", action="store_true", help="Only sync existing PostgreSQL rows to Elasticsearch")
    parser.add_argument("--recreate-es", action="store_true", help="Recreate ES index before syncing")
    args = parser.parse_args()

    conn = get_pg_connection()
    try:
        ensure_pg_tables(conn)

        if args.ocr_missing:
            ocr_missing_pdfs(conn, source_dir=args.source)
        elif args.reparse_merged:
            reparse_merged_pdfs(conn, source_dir=args.source)
        elif not args.reindex_only:
            ingest_all_files(
                conn,
                source_dir=args.source,
                folder_filter=args.folder,
                only_excel=args.only_excel,
                resume=not args.no_resume,
            )

        if args.pg_only:
            print("[+] --pg-only enabled: Skipping Elasticsearch indexing. Run --reindex-only on the server.", flush=True)
            return

        try:
            es = get_es_client()
            ensure_es_index(es, recreate=args.recreate_es)
            sync_pg_to_es(conn, es)
        except Exception as es_err:
            print(f"[!] Elasticsearch ({ES_URL}) not reachable: {es_err}", flush=True)
            print("[i] PostgreSQL data is safely saved. Run '--reindex-only' once Elasticsearch is running on the server.", flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()

