"""Bulk Excel/CSV entity screener upload and Excel report export."""

import io
import json
import os
import re
import time
import difflib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Depends, BackgroundTasks
from fastapi.responses import StreamingResponse

from app.core.state import (
    INDEX_PATTERN,
    _ALL_INDIAN_STATES_LIST,
    get_current_user,
    _require_paid_user,
    _is_criminal_record_py,
    log_query,
)
from app.routers.search import search_records
from app.schemas.models import SearchRequest, ScreenerRequest, ReportRequest, CompleteReportRequest

router = APIRouter()


def _excel_safe(val: Any) -> Any:
    """Neutralize Excel/CSV Formula Injection (DDE) for strings starting with =, +, -, @, tab, or CR."""
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def _read_tabular_rows(filename: str, content: bytes) -> list:
    """Reads all non-empty rows from an uploaded .csv, .xlsx, or .xls file."""
    filename_lower = (filename or "").lower()
    raw_rows = []
    if filename_lower.endswith(".csv"):
        import csv
        text_stream = io.StringIO(content.decode("utf-8-sig", errors="replace"))
        reader = csv.reader(text_stream)
        raw_rows = [list(r) for r in reader if any(str(c).strip() for c in r)]
    elif filename_lower.endswith(".xls") and not filename_lower.endswith(".xlsx"):
        import xlrd
        book = xlrd.open_workbook(file_contents=content)
        sheet = book.sheet_by_index(0)
        for rx in range(sheet.nrows):
            row = [sheet.cell_value(rx, cx) for cx in range(sheet.ncols)]
            if any(c is not None and str(c).strip() for c in row):
                raw_rows.append(row)
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        for row in ws.iter_rows(values_only=True):
            if any(c is not None and str(c).strip() for c in row):
                raw_rows.append(list(row))
        wb.close()
    return raw_rows


def _detect_screener_columns(raw_rows: list) -> dict:
    """Detects header row and suggests non-colliding column indices for Batch Screener."""
    NAME_ALIASES = [
        "name", "full name", "entity name", "party name", "borrower name",
        "company name", "customer name", "client name", "vendor name",
        "contractor name", "applicant name", "accused name", "director name",
        "individual name", "person name", "litigant name", "counterparty name",
        "firm name", "organization name", "account name", "subject name", "target name",
        "borrower", "customer", "client", "vendor", "contractor",
        "counterparty", "applicant", "petitioner", "respondent", "litigant",
        "accused", "defendant", "director", "obligor", "debtor",
        "guarantor", "individual", "entity", "company", "party", "firm",
    ]
    PAN_ALIASES = ["pan no", "pan number", "pan_no", "pancard", "tax id", "id number", "cin", "pan"]
    ADDRESS_ALIASES = ["address", "registered address", "residence", "addr", "location", "city"]
    REGION_ALIASES = ["region", "zone", "area", "branch", "territory"]
    STATE_ALIASES = ["state", "state name", "state_name", "province"]
    DISTRICT_ALIASES = ["district", "district name", "district_name"]
    FATHER_ALIASES = ["father name", "fathers name", "father s name", "husband name", "spouse name", "guardian name", "relative name", "s o", "w o", "father"]
    AGE_ALIASES = ["age", "years", "age yrs", "candidate age", "dob", "date of birth"]
    PIN_ALIASES = ["pin code", "pincode", "pin", "postal code", "zip", "police station", "locality"]
    SL_ALIASES = ["sl no", "s.no", "sno", "sr no", "serial no", "sr", "serial", "sl", "id", "#"]

    def _clean(c: str) -> str:
        return re.sub(r'[^A-Z0-9]', ' ', str(c or '').upper()).strip()

    def find_col(headers_cleaned: list, aliases: list, exclude: Optional[set] = None) -> Optional[int]:
        skip = exclude or set()
        for alias in aliases:
            a_clean = _clean(alias)
            if not a_clean:
                continue
            for i, h in enumerate(headers_cleaned):
                if i in skip or not h:
                    continue
                if a_clean == h:
                    return i
        for alias in aliases:
            a_clean = _clean(alias)
            if len(a_clean) < 3:
                continue
            for i, h in enumerate(headers_cleaned):
                if i in skip or not h:
                    continue
                if f" {a_clean} " in f" {h} ":
                    return i
        return None

    header_idx = 0
    raw_headers = []
    mapping = {k: None for k in ("name", "pan", "address", "region", "state", "district", "father_name", "age", "pin_code", "sl_no")}

    for r_idx, row in enumerate(raw_rows[:15]):
        non_empty = [c for c in row if c is not None and str(c).strip()]
        if len(non_empty) <= 1 and (r_idx + 1 < len(raw_rows)) and len([c for c in raw_rows[r_idx + 1] if c is not None and str(c).strip()]) > 1:
            continue
        cleaned = [_clean(c) for c in row]
        found_name = find_col(cleaned, NAME_ALIASES)
        if found_name is not None:
            header_idx = r_idx
            raw_headers = [str(c).strip() if c is not None and str(c).strip() else f"Column {i + 1}" for i, c in enumerate(row)]
            used = {found_name}
            mapping["name"] = found_name

            def _claim(aliases):
                c_idx = find_col(cleaned, aliases, exclude=used)
                if c_idx is not None:
                    used.add(c_idx)
                return c_idx

            mapping["pan"] = _claim(PAN_ALIASES)
            mapping["address"] = _claim(ADDRESS_ALIASES)
            mapping["region"] = _claim(REGION_ALIASES)
            mapping["state"] = _claim(STATE_ALIASES)
            mapping["district"] = _claim(DISTRICT_ALIASES)
            mapping["father_name"] = _claim(FATHER_ALIASES)
            mapping["age"] = _claim(AGE_ALIASES)
            mapping["pin_code"] = _claim(PIN_ALIASES)
            mapping["sl_no"] = _claim(SL_ALIASES)
            break

    if mapping["name"] is None:
        row_0 = raw_rows[0]
        raw_headers = [str(c).strip() if c is not None and str(c).strip() else f"Column {i + 1}" for i, c in enumerate(row_0)]
        header_idx = 0
        for col_cand in range(len(row_0)):
            samples = [str(raw_rows[r][col_cand]).strip() for r in range(min(5, len(raw_rows))) if col_cand < len(raw_rows[r])]
            if any(len(s) > 2 and not s.isdigit() for s in samples):
                mapping["name"] = col_cand
                break
        if mapping["name"] is None:
            mapping["name"] = 0

    return {"header_idx": header_idx, "raw_headers": raw_headers, "mapping": mapping}


@router.post("/api/screener/preview-columns")
async def preview_screener_columns(
    file: UploadFile = File(...),
    current_user: str = Depends(get_current_user),
):
    """Fast header & 3-row preview so users can confirm/map Excel or CSV columns before screening."""
    _require_paid_user(current_user)
    fname_lower = (file.filename or "").lower()
    if not fname_lower.endswith((".xlsx", ".xls", ".csv")):
        raise HTTPException(status_code=400, detail="Only .xlsx, .xls, and .csv files are supported.")
    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Uploaded file exceeds the 5 MB safety limit.")

    try:
        raw_rows = _read_tabular_rows(file.filename or "", content)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to read file: {e}")

    if not raw_rows:
        raise HTTPException(status_code=400, detail="Uploaded file is empty or contains no data.")

    det = _detect_screener_columns(raw_rows)
    header_idx = det["header_idx"]
    raw_headers = det["raw_headers"]
    data_rows = [r for r in raw_rows[header_idx + 1:] if r and any(c is not None and str(c).strip() for c in r)]

    preview_rows = []
    for r in data_rows[:3]:
        row_vals = []
        for ci in range(len(raw_headers)):
            v = r[ci] if ci < len(r) else ""
            row_vals.append("" if v is None else str(v).strip()[:80])
        preview_rows.append(row_vals)

    return {
        "success": True,
        "file_name": file.filename,
        "total_rows": len(data_rows),
        "header_row_index": header_idx,
        "headers": [{"index": i, "name": h} for i, h in enumerate(raw_headers)],
        "suggested_mapping": det["mapping"],
        "preview_rows": preview_rows,
    }


@router.post("/upload-screener")
async def upload_screener(
    file: UploadFile = File(...),
    court_type: str = Form("all"),
    threshold: float = Form(0.90),
    column_map: Optional[str] = Form(None),
    current_user: str = Depends(get_current_user)
):
    """
    Dynamic Excel parser + Elasticsearch name matching.
    - Uses identical ES phonetic search as Interactive Search for parity.
    - Supports court_type: all | district | high | supreme
    """
    # SEC-007: Require paid/admin user + enforce strict file extension & 5MB size limit
    _require_paid_user(current_user)
    fname_lower = (file.filename or "").lower()
    if not fname_lower.endswith((".xlsx", ".xls", ".csv")):
        raise HTTPException(status_code=400, detail="Unsupported file format. Please upload an .xlsx, .xls, or .csv file.")

    try:
        import openpyxl
    except ImportError:
        raise HTTPException(status_code=500, detail="openpyxl not installed. Run: pip install openpyxl")

    MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Uploaded file exceeds the 5 MB maximum size limit.")

    NAME_ALIASES = [
        "name", "party name", "entity name", "company name", "borrower name",
        "customer name", "client name", "vendor name", "contractor name",
        "counterparty name", "applicant name", "petitioner name", "respondent name",
        "litigant name", "accused name", "defendant name", "director name",
        "obligor name", "debtor name", "guarantor name", "individual name",
        "firm name", "organization name", "account name", "subject name", "target name",
        "borrower", "customer", "client", "vendor", "contractor",
        "counterparty", "applicant", "petitioner", "respondent", "litigant",
        "accused", "defendant", "director", "obligor", "debtor",
        "guarantor", "individual", "entity", "company", "party", "firm"
    ]
    PAN_ALIASES      = ["pan no", "pan number", "pan_no", "pancard", "tax id", "id number", "cin", "pan"]
    ADDRESS_ALIASES  = ["address", "registered address", "residence", "addr", "location", "city"]
    REGION_ALIASES   = ["region", "zone", "area", "branch", "territory"]
    STATE_ALIASES    = ["state", "state name", "state_name", "province"]
    DISTRICT_ALIASES = ["district", "district name", "district_name"]
    FATHER_ALIASES   = ["father name", "fathers name", "father s name", "husband name", "spouse name", "guardian name", "relative name", "s o", "w o", "father"]
    AGE_ALIASES      = ["age", "years", "age yrs", "candidate age"]
    PIN_ALIASES      = ["pin code", "pincode", "pin", "postal code", "zip", "police station", "locality"]
    SL_ALIASES       = ["sl no", "s.no", "sno", "sr no", "serial no", "sr", "serial", "sl", "id", "#"]

    def _clean_header_cell(c: str) -> str:
        return re.sub(r'[^A-Z0-9]', ' ', str(c or '').upper()).strip()

    def find_col(headers_cleaned: list, aliases: list, exclude: Optional[set] = None) -> Optional[int]:
        skip = exclude or set()
        # Pass 1: exact header match
        for alias in aliases:
            a_clean = _clean_header_cell(alias)
            if not a_clean:
                continue
            for i, h in enumerate(headers_cleaned):
                if i in skip or not h:
                    continue
                if a_clean == h:
                    return i
        # Pass 2: alias contained as whole phrase inside a longer header (e.g. "CANDIDATE STATE NAME" contains "STATE NAME")
        # Never match `h in a_clean` so short headers like "NAME" never collide with "STATE NAME" / "DISTRICT NAME"
        for alias in aliases:
            a_clean = _clean_header_cell(alias)
            if len(a_clean) < 3:
                continue
            for i, h in enumerate(headers_cleaned):
                if i in skip or not h:
                    continue
                if f" {a_clean} " in f" {h} ":
                    return i
        return None

    try:
        filename_lower = (file.filename or "").lower()
        raw_rows = []

        if filename_lower.endswith(".csv"):
            import csv
            text_stream = io.StringIO(content.decode("utf-8", errors="replace"))
            reader = csv.reader(text_stream)
            raw_rows = [list(r) for r in reader if any(str(c).strip() for c in r)]
        else:
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.active
            for row in ws.iter_rows(values_only=True):
                if any(c is not None and str(c).strip() for c in row):
                    raw_rows.append(list(row))
            wb.close()

        if not raw_rows:
            raise HTTPException(status_code=400, detail="Uploaded file is empty or contains no data.")

        det = _detect_screener_columns(raw_rows)
        header_idx = det["header_idx"]
        raw_headers = det["raw_headers"]
        auto_map = det["mapping"]

        # If user explicitly mapped columns in UI, strictly honor their selection!
        user_map = None
        if column_map and column_map.strip():
            try:
                parsed_map = json.loads(column_map)
                if isinstance(parsed_map, dict):
                    user_map = parsed_map
            except Exception:
                user_map = None

        def _resolve_col(key: str) -> Optional[int]:
            if user_map is not None:
                val = user_map.get(key)
                if val is None or val == "" or str(val).strip() == "-1":
                    return None
                try:
                    idx_val = int(val)
                    return idx_val if 0 <= idx_val < len(raw_headers) else None
                except Exception:
                    return None
            return auto_map.get(key)

        name_col = _resolve_col("name")
        if name_col is None:
            name_col = auto_map.get("name") or 0
        pan_col = _resolve_col("pan")
        addr_col = _resolve_col("address")
        reg_col = _resolve_col("region")
        state_col = _resolve_col("state")
        dist_col = _resolve_col("district")
        father_col = _resolve_col("father_name")
        age_col = _resolve_col("age")
        pin_col = _resolve_col("pin_code")
        sl_col = _resolve_col("sl_no")

        entities = []
        for row in raw_rows[header_idx + 1:]:
            if not row or all(c is None or str(c).strip() == "" for c in row):
                continue
            raw_name = row[name_col] if name_col < len(row) else None
            name = str(raw_name).strip() if raw_name is not None else ""
            if not name or name.lower() in ("none", "nan", "n/a", "-", "null", "nil", ""):
                continue

            def safe_get(col):
                if col is None or col >= len(row): return ""
                v = row[col]
                return str(v).strip() if v is not None and str(v).lower() not in ("none", "nan", "n/a", "null") else ""

            addr_val = safe_get(addr_col)
            state_val = safe_get(state_col)
            dist_val = safe_get(dist_col)
            father_val = safe_get(father_col)
            pin_val = safe_get(pin_col)
            age_str = safe_get(age_col)
            age_int = None
            if age_str:
                m_age = re.search(r'\b(\d{2,3})\b', age_str)
                if m_age:
                    parsed_a = int(m_age.group(1))
                    if 18 <= parsed_a <= 110:
                        age_int = parsed_a

            # Auto-extract state & 6-digit pin from address if dedicated columns are absent
            if not pin_val and addr_val:
                m_pin = re.search(r'\b([1-9]\d{5})\b', addr_val)
                if m_pin:
                    pin_val = m_pin.group(1)
            if not state_val and addr_val:
                addr_low = addr_val.lower()
                for st_name in _ALL_INDIAN_STATES_LIST:
                    if st_name.lower() in addr_low:
                        state_val = st_name
                        break

            entities.append({
                "sl_no":       safe_get(sl_col) or str(len(entities) + 1),
                "name":        name,
                "pan":         safe_get(pan_col),
                "address":     addr_val,
                "region":      safe_get(reg_col),
                "state":       state_val,
                "district":    dist_val,
                "father_name": father_val,
                "age":         age_int,
                "pin_code":    pin_val,
            })

        detected_columns = {
            "name":    raw_headers[name_col] if name_col is not None and name_col < len(raw_headers) else f"Column {name_col+1}",
            "pan":     raw_headers[pan_col]  if pan_col  is not None and pan_col < len(raw_headers)  else None,
            "address": raw_headers[addr_col] if addr_col is not None and addr_col < len(raw_headers) else None,
            "region":  raw_headers[reg_col]  if reg_col  is not None and reg_col < len(raw_headers)  else None,
            "sl_no":   raw_headers[sl_col]   if sl_col   is not None and sl_col < len(raw_headers)   else None,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse file: {e}")

    if not entities:
        raise HTTPException(status_code=400, detail="No valid entity names found in uploaded file.")

    # ── ES Matching ──
    target_index = INDEX_PATTERN
    if court_type == "district":
        target_index = "court_records"
    elif court_type == "high":
        target_index = "high_court_records"
    elif court_type == "supreme":
        target_index = "supreme_court_records"

    results = []
    
    # Process each entity across ALL 4 verification sources in parallel
    overall_has_criminal = False
    total_aml_matches = 0
    total_mca_matches = 0
    total_dt_matches = 0

    min_thresh_pct = threshold * 100.0 if threshold <= 1.0 else float(threshold)
    threshold_ratio = min_thresh_pct / 100.0

    for entity in entities:
        name = entity["name"]
        pan_val = entity.get("pan") or None

        req = SearchRequest(
            name=name,
            state=entity.get("state") or None,
            district=entity.get("district") or None,
            court_type=court_type,
            page=1,
            size=50,
            threshold=threshold_ratio,
            father_name=entity.get("father_name") or None,
            age=entity.get("age"),
            location_hint=entity.get("pin_code") or None,
        )

        def _run_courts():
            try:
                res = search_records(req, current_user=current_user, log_query_type=None)
                from app.core.logging_config import get_logger
                get_logger("watchdog.screener").info(
                    f"Batch court lookup '{name}' (court={court_type}, thresh={min_thresh_pct}%): {len(res.get('data') or [])} raw hit(s)",
                    extra={"event": "batch_court_search", "query": name, "result_count": len(res.get("data") or [])},
                )
                return res
            except Exception as e:
                from app.core.logging_config import get_logger
                get_logger("watchdog.screener").warning(
                    f"Batch court lookup error for '{name}': {e}",
                    extra={"event": "batch_court_error", "query": name},
                )
                return {"success": False, "data": []}

        def _run_aml():
            try:
                from app.services.opensanctions_service import screen_subject
                return screen_subject(name=name, identifier=pan_val, country="in", min_score=0.75, size=10)
            except Exception as e:
                print(f"[BatchScreener] AML warning for '{name}': {e}")
                return {"success": True, "total_matches": 0, "category_counts": {}, "matches": []}

        def _run_mca():
            try:
                from app.services.mca_service import screen_mca
                return screen_mca(name=name, min_score=0.78, size=10)
            except Exception as e:
                print(f"[BatchScreener] MCA warning for '{name}': {e}")
                return {"success": True, "total_matches": 0, "category_counts": {}, "matches": []}

        def _run_dt():
            try:
                from app.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
                return screen_defaulters_and_tribunals(name=name, pan=pan_val, threshold=0.75, limit=15)
            except Exception as e:
                print(f"[BatchScreener] Defaulters/Tribunals warning for '{name}': {e}")
                return {"success": True, "defaulter_count": 0, "tribunal_count": 0, "defaulters": [], "tribunals": []}

        with ThreadPoolExecutor(max_workers=4) as pool:
            f_courts = pool.submit(_run_courts)
            f_aml = pool.submit(_run_aml)
            f_mca = pool.submit(_run_mca)
            f_dt = pool.submit(_run_dt)
            search_res = f_courts.result()
            aml_res = f_aml.result()
            mca_res = f_mca.result()
            dt_res = f_dt.result()
        
        matches = []
        max_entity_sim = 0.0
        state_name = None
        has_criminal = False
        has_pending_crim = False
        
        if search_res.get("success") and search_res.get("data"):
            for rec in search_res["data"]:
                confidence = rec.get("confidence", 0)
                if confidence > max_entity_sim:
                    max_entity_sim = confidence
                    state_name = rec.get("state_name")
                if confidence >= min_thresh_pct:
                    is_crim = _is_criminal_record_py(rec)
                    if is_crim:
                        has_criminal = True
                        overall_has_criminal = True
                        rec_status = str(rec.get("case_status") or rec.get("status") or "").lower()
                        if any(term in rec_status for term in ("pending", "active", "hearing", "stage", "trial", "pre-trial")):
                            has_pending_crim = True

                    src_idx = str(rec.get("source_index") or "").strip().lower()
                    if src_idx == "supreme_court_records" or court_type == "supreme":
                        court_level = "Supreme Court"
                        resolved_court_name = rec.get("court_name") or "Supreme Court of India"
                        resolved_state = rec.get("state_name") or "Supreme Court of India"
                        resolved_district = rec.get("district_name") or "New Delhi"
                    elif src_idx == "high_court_records" or court_type == "high":
                        court_level = "High Court"
                        resolved_state = rec.get("state_name") or ""
                        resolved_court_name = rec.get("court_name") or (f"High Court of {resolved_state}" if resolved_state else "High Court")
                        resolved_district = rec.get("district_name") or ""
                    else:
                        court_level = "District Court"
                        resolved_state = rec.get("state_name") or ""
                        resolved_district = rec.get("district_name") or ""
                        resolved_court_name = rec.get("court_name") or "District Court"

                    acts_list = rec.get("acts_sections") or []
                    under_acts_val = rec.get("under_acts") or rec.get("acts") or rec.get("act") or (", ".join(str(a) for a in acts_list if a) if isinstance(acts_list, list) else str(acts_list or ""))
                    under_sec_val = rec.get("under_sections") or rec.get("sections") or rec.get("section") or ""

                    matches.append({
                        "id":                  rec.get("cnr") or rec.get("diary_number") or str(rec.get("id") or ""),
                        "cnr":                 rec.get("cnr") or rec.get("diary_number") or "",
                        "diary_number":        rec.get("diary_number") or "",
                        "party_name":          rec.get("party_name") or "",
                        "petitioner":          rec.get("petitioner") or rec.get("petitioner_name") or rec.get("pet_name") or "",
                        "petitioner_advocate": rec.get("petitioner_advocate") or rec.get("pet_advocate") or rec.get("pet_adv") or "",
                        "respondent":          rec.get("respondent") or rec.get("respondent_name") or rec.get("res_name") or "",
                        "respondent_advocate": rec.get("respondent_advocate") or rec.get("res_advocate") or rec.get("res_adv") or "",
                        "case_type":           rec.get("case_type") or rec.get("caseType") or ("Criminal Case" if is_crim else "Civil Proceeding"),
                        "case_number":         rec.get("case_number") or rec.get("registration_number") or "",
                        "case_year":           rec.get("case_year") or rec.get("filing_year") or rec.get("reg_year") or "",
                        "acts_sections":       acts_list,
                        "under_acts":          under_acts_val,
                        "under_sections":      under_sec_val,
                        "is_criminal":         is_crim,
                        "filing_date":         str(rec.get("filing_date") or rec.get("date_of_filing") or ""),
                        "registration_date":   str(rec.get("registration_date") or rec.get("date_of_registration") or rec.get("reg_date") or ""),
                        "next_hearing_date":   str(rec.get("next_hearing_date") or rec.get("next_date") or ""),
                        "decision_date":       str(rec.get("decision_date") or rec.get("disposal_date") or rec.get("date_of_decision") or ""),
                        "case_status":         rec.get("case_status") or rec.get("status") or rec.get("stage_of_case") or "",
                        "judge_name":          rec.get("judge_name") or rec.get("judge") or rec.get("coram") or rec.get("bench") or "",
                        "court_level":         court_level,
                        "state_name":          resolved_state,
                        "district_name":       resolved_district,
                        "court_name":          resolved_court_name,
                        "source_index":        src_idx or target_index,
                        "similarity":          confidence,
                        "similarity_score":    confidence,
                        "disposal_is_final":   rec.get("disposal_is_final", False),
                        "disposal_nature":     rec.get("disposal_nature") or rec.get("nature_of_disposal") or "",
                    })

        aml_matches = aml_res.get("matches") or []
        aml_count = int(aml_res.get("total_matches", len(aml_matches)) or 0)
        os_cats = aml_res.get("category_counts") or {}
        has_sanction_or_crime = (os_cats.get("sanctions", 0) > 0) or (os_cats.get("crime", 0) > 0) or (os_cats.get("debarment", 0) > 0)

        mca_matches = mca_res.get("matches") or []
        mca_count = int(mca_res.get("total_matches", len(mca_matches)) or 0)

        dt_defaulters = dt_res.get("defaulters") or []
        dt_tribunals = dt_res.get("tribunals") or []
        defaulter_count = int(dt_res.get("defaulter_count", len(dt_defaulters)) or 0)
        tribunal_count = int(dt_res.get("tribunal_count", len(dt_tribunals)) or 0)

        total_aml_matches += aml_count
        total_mca_matches += mca_count
        total_dt_matches += (defaulter_count + tribunal_count)

        # Quad-source risk assessment: High Risk if criminal case, global sanction/crime, or RBI willful defaulter
        is_high_risk = has_criminal or has_sanction_or_crime or (defaulter_count > 0)
        if is_high_risk:
            overall_has_criminal = True
        entity_risk = "high" if is_high_risk else "low"
        entity_status = ("pending" if (has_pending_crim or has_sanction_or_crime or defaulter_count > 0) else "disposed") if is_high_risk else "clear"
        total_quad = len(matches) + aml_count + mca_count + defaulter_count + tribunal_count

        # Log this specific query under screener_query
        log_query(current_user, "screener_query", state_name, entity_risk, search_query=name, details=f"Batch File: {file.filename}, Row {entity['sl_no']}", case_status=entity_status)
        
        results.append({
            "sl_no":           entity["sl_no"],
            "query_name":      name,
            "pan":             entity["pan"],
            "address":         entity["address"],
            "region":          entity["region"],
            "father_name":     entity.get("father_name") or "",
            "age":             entity.get("age"),
            "pin_code":        entity.get("pin_code") or "",
            "match_count":     len(matches),
            "matches":         matches,
            "aml_count":       aml_count,
            "aml_matches":     aml_matches[:10],
            "mca_count":       mca_count,
            "mca_matches":     mca_matches[:10],
            "defaulter_count": defaulter_count,
            "tribunal_count":  tribunal_count,
            "defaulters":      dt_defaulters[:10],
            "tribunals":       dt_tribunals[:10],
            "total_quad_matches": total_quad,
            "has_criminal":    is_high_risk,
            "risk_level":      entity_risk
        })
        
    # Log the complete batch upload summary (High Risk if any criminal/sanction/defaulter found in batch, else Low Risk)
    overall_risk = "high" if overall_has_criminal else "low"
    overall_status = "pending" if overall_has_criminal else "clear"
    log_query(current_user, "screener_upload", None, overall_risk, case_status=overall_status)

    return {
        "success":          True,
        "file_name":        file.filename,
        "total_entities":   len(entities),
        "total_matched":    sum(1 for r in results if r["match_count"] > 0),
        "total_quad_matched": sum(1 for r in results if r["total_quad_matches"] > 0),
        "total_aml_matches": total_aml_matches,
        "total_mca_matches": total_mca_matches,
        "total_dt_matches":  total_dt_matches,
        "results":          results,
        "court_type":       court_type,
        "threshold_pct":    round(min_thresh_pct, 1),
        "detected_columns": detected_columns,
        "overall_risk":     overall_risk
    }



@router.post("/download-screener-report")
def download_screener_report(req: ReportRequest, current_user: str = Depends(get_current_user)):
    """Generate and stream a styled .xlsx report for a single screened entity."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=500, detail="openpyxl not installed")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Screening Report"

    # ── Colour palette ──
    DARK_BG    = "0F121D"
    PURPLE     = "7C3AED"
    GREEN      = "059669"
    ORANGE     = "D97706"
    WHITE      = "FFFFFF"
    LIGHT_GREY = "1E2235"
    MID_GREY   = "374151"

    def cell_style(cell, bold=False, fg=WHITE, bg=None, size=11, align="left", wrap=False):
        cell.font      = Font(name="Calibri", bold=bold, color=fg, size=size)
        cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if bg:
            cell.fill = PatternFill("solid", fgColor=bg)

    thin = Side(style="thin", color="374151")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ── Title banner ──
    ws.merge_cells("A1:H1")
    ws["A1"] = "WATCH DOG AI — Name Screening Verification Report"
    cell_style(ws["A1"], bold=True, fg=WHITE, bg=PURPLE, size=14, align="center")
    ws.row_dimensions[1].height = 32

    # ── Entity info block ──
    has_crim = any(m.get("is_criminal") or _is_criminal_record_py(m) for m in req.matches)
    info_rows = [
        ("Searched Name", req.query_name),
        ("PAN Number",    req.pan or "N/A"),
        ("Address",       req.address or "N/A"),
        ("Region",        req.region or "N/A"),
        ("Total Matches", str(len(req.matches))),
        ("Risk Profile",  "HIGH RISK (Criminal Proceeding Identified)" if has_crim else "LOW RISK (Civil Only / No Criminal Cases)")
    ]
    for i, (label, value) in enumerate(info_rows, start=2):
        ws[f"A{i}"] = label
        ws[f"B{i}"] = _excel_safe(value)
        cell_style(ws[f"A{i}"], bold=True, fg="A78BFA", bg=LIGHT_GREY)
        val_fg = "F87171" if label == "Risk Profile" and has_crim else ("34D399" if label == "Risk Profile" else WHITE)
        cell_style(ws[f"B{i}"], bold=(label == "Risk Profile"), fg=val_fg, bg=DARK_BG)
        ws.merge_cells(f"B{i}:I{i}")
    ws.row_dimensions[8].height = 4  # spacer

    # ── Match table header ──
    header_row = 9
    headers = ["#", "Party Name (DB)", "CNR", "Case Type", "Similarity %",
               "Registration Date", "State", "District", "Court Name"]
    col_widths = [4, 38, 22, 16, 14, 18, 16, 18, 22]

    for col_idx, (h, w) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=h)
        cell_style(cell, bold=True, fg=WHITE, bg=MID_GREY, align="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(col_idx)].width = w
    ws.row_dimensions[header_row].height = 22

    # ── Match rows ──
    for r_idx, match in enumerate(req.matches, start=1):
        row = header_row + r_idx
        sim = match.get("similarity", 0)
        sim_color = GREEN if sim >= 95 else (ORANGE if sim >= 90 else "DC2626")
        row_bg = DARK_BG if r_idx % 2 == 0 else LIGHT_GREY

        cType = "District Court"
        if match.get("source_index") == "high_court_records":
            cType = "High Court"
        elif match.get("source_index") == "supreme_court_records":
            cType = "Supreme Court"

        is_crim_row = match.get("is_criminal") or _is_criminal_record_py(match)
        case_type_val = match.get("case_type") or ("CRIMINAL" if is_crim_row else "CIVIL")

        values = [
            r_idx,
            match.get("party_name", ""),
            match.get("cnr", ""),
            case_type_val,
            f"{sim}%",
            match.get("registration_date", ""),
            match.get("state_name", ""),
            match.get("district_name", ""),
            cType,
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col_idx, value=_excel_safe(val))
            fg = "F87171" if col_idx == 4 and is_crim_row else (sim_color if col_idx == 5 else WHITE)
            cell_style(cell, fg=fg, bg=row_bg, align="center" if col_idx in (1, 4, 5, 6) else "left", wrap=(col_idx == 2))
            cell.border = border
        ws.row_dimensions[row].height = 18

    # ── Stream the workbook ──
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    safe_name = req.query_name.replace(" ", "_")[:40]
    filename  = f"{safe_name}_Screening_Report.xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@router.post("/download-complete-screener-report")
def download_complete_screener_report(req: CompleteReportRequest, current_user: str = Depends(get_current_user)):
    """Generate and stream a styled .xlsx report for ALL screened entities in the batch."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=500, detail="openpyxl not installed")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Complete Batch Summary"

    DARK_BG    = "0F121D"
    PURPLE     = "7C3AED"
    GREEN      = "059669"
    ORANGE     = "D97706"
    WHITE      = "FFFFFF"
    LIGHT_GREY = "1E2235"
    MID_GREY   = "374151"

    def cell_style(cell, bold=False, fg=WHITE, bg=None, size=11, align="left", wrap=False):
        cell.font      = Font(name="Calibri", bold=bold, color=fg, size=size)
        cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if bg:
            cell.fill = PatternFill("solid", fgColor=bg)

    thin = Side(style="thin", color="374151")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells("A1:M1")
    ws["A1"] = "WATCH DOG AI — Complete Quad-Source Batch Screening Summary"
    cell_style(ws["A1"], bold=True, fg=WHITE, bg=PURPLE, size=14, align="center")
    ws.row_dimensions[1].height = 32

    header_row = 3
    headers = ["#", "Searched Name", "Party Name (DB)", "CNR", "Case Type", "Similarity %",
               "Registration Date", "State", "District", "Court Name", "AML / PEP", "MCA", "Defaulters / Tribunals"]
    col_widths = [5, 28, 38, 22, 16, 14, 18, 16, 18, 22, 12, 10, 20]

    for col_idx, (h, w) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=h)
        cell_style(cell, bold=True, fg=WHITE, bg=MID_GREY, align="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(col_idx)].width = w
    ws.row_dimensions[header_row].height = 22

    current_row = header_row + 1
    
    for r_idx, entity in enumerate(req.results, start=1):
        row_bg = DARK_BG if r_idx % 2 == 0 else LIGHT_GREY
        searched_name = entity.query_name
        aml_c = entity.aml_count or 0
        mca_c = entity.mca_count or 0
        dt_c = (entity.defaulter_count or 0) + (entity.tribunal_count or 0)
        
        if not entity.matches:
            # Add a single row indicating No Court Match (with quad-source counts)
            values = [
                r_idx, searched_name, "No Court Match", "—", "—", "—", "—", "—", "—", "—",
                aml_c, mca_c, dt_c
            ]
            for col_idx, val in enumerate(values, start=1):
                cell = ws.cell(row=current_row, column=col_idx, value=_excel_safe(val))
                cell_style(cell, fg=WHITE, bg=row_bg, align="center" if col_idx in (1, 5, 6, 11, 12, 13) else "left", wrap=True)
                cell.border = border
            ws.row_dimensions[current_row].height = 18
            current_row += 1
        else:
            # Add a row for each match
            for m_idx, match in enumerate(entity.matches):
                sim = match.get("similarity", 0)
                sim_color = GREEN if sim >= 95 else (ORANGE if sim >= 90 else "DC2626")
                
                cType = "District Court"
                if match.get("source_index") == "high_court_records":
                    cType = "High Court"
                elif match.get("source_index") == "supreme_court_records":
                    cType = "Supreme Court"

                is_crim_row = match.get("is_criminal") or _is_criminal_record_py(match)
                case_type_val = match.get("case_type") or ("CRIMINAL" if is_crim_row else "CIVIL")

                values = [
                    r_idx if m_idx == 0 else "",
                    searched_name if m_idx == 0 else "",
                    match.get("party_name", ""),
                    match.get("cnr", ""),
                    case_type_val,
                    f"{sim}%",
                    match.get("registration_date", ""),
                    match.get("state_name", ""),
                    match.get("district_name", ""),
                    cType,
                    aml_c if m_idx == 0 else "",
                    mca_c if m_idx == 0 else "",
                    dt_c if m_idx == 0 else "",
                ]
                for col_idx, val in enumerate(values, start=1):
                    cell = ws.cell(row=current_row, column=col_idx, value=_excel_safe(val))
                    fg = "F87171" if col_idx == 5 and is_crim_row else (sim_color if col_idx == 6 else WHITE)
                    cell_style(cell, fg=fg, bg=row_bg, align="center" if col_idx in (1, 5, 6, 11, 12, 13) else "left", wrap=(col_idx in (2, 3)))
                    cell.border = border
                ws.row_dimensions[current_row].height = 18
                current_row += 1

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = "Complete_Batch_Screener_Report.xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

