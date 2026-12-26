"""Bulk Excel/CSV entity screener upload and Excel report export."""

import io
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


@router.post("/upload-screener")
async def upload_screener(
    file: UploadFile = File(...),
    court_type: str = Form("all"),
    threshold: float = Form(0.90),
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

    def find_col(headers_cleaned: list, aliases: list) -> Optional[int]:
        for alias in aliases:
            a_clean = _clean_header_cell(alias)
            for i, h in enumerate(headers_cleaned):
                if not h:
                    continue
                if a_clean == h or a_clean in h or h in a_clean:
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

        header_idx = None
        name_col = None
        pan_col = None
        addr_col = None
        reg_col = None
        state_col = None
        dist_col = None
        father_col = None
        age_col = None
        pin_col = None
        sl_col = None
        raw_headers = []

        # Search top 15 rows for the true table header (skips decorative titles / blank rows)
        for r_idx, row in enumerate(raw_rows[:15]):
            non_empty = [c for c in row if c is not None and str(c).strip()]
            if len(non_empty) <= 1 and (r_idx + 1 < len(raw_rows)) and len([c for c in raw_rows[r_idx + 1] if c is not None and str(c).strip()]) > 1:
                continue
            row_headers_cleaned = [_clean_header_cell(c) for c in row]
            found_name = find_col(row_headers_cleaned, NAME_ALIASES)
            if found_name is not None:
                header_idx = r_idx
                name_col = found_name
                raw_headers = [str(c).strip() if c is not None else "" for c in row]
                pan_col = find_col(row_headers_cleaned, PAN_ALIASES)
                addr_col = find_col(row_headers_cleaned, ADDRESS_ALIASES)
                reg_col = find_col(row_headers_cleaned, REGION_ALIASES)
                state_col = find_col(row_headers_cleaned, STATE_ALIASES)
                dist_col = find_col(row_headers_cleaned, DISTRICT_ALIASES)
                father_col = find_col(row_headers_cleaned, FATHER_ALIASES)
                age_col = find_col(row_headers_cleaned, AGE_ALIASES)
                pin_col = find_col(row_headers_cleaned, PIN_ALIASES)
                sl_col = find_col(row_headers_cleaned, SL_ALIASES)
                break

        # Fallback if no explicit header matched: check first column with textual names
        if name_col is None:
            row_0 = raw_rows[0]
            raw_headers = [str(c).strip() if c is not None else f"Column {i+1}" for i, c in enumerate(row_0)]
            for col_cand in range(len(row_0)):
                samples = [str(raw_rows[r][col_cand]).strip() for r in range(min(5, len(raw_rows))) if col_cand < len(raw_rows[r])]
                if any(len(s) > 2 and not s.isdigit() for s in samples):
                    name_col = col_cand
                    header_idx = 0
                    break
            if name_col is None:
                name_col = 0
                header_idx = 0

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
            threshold=threshold,
            father_name=entity.get("father_name") or None,
            age=entity.get("age"),
            location_hint=entity.get("pin_code") or None,
        )

        def _run_courts():
            try:
                return search_records(req, current_user=current_user, log_query_type=None)
            except Exception as e:
                print(f"[BatchScreener] Courts warning for '{name}': {e}")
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
                if confidence >= (threshold * 100):
                    is_crim = _is_criminal_record_py(rec)
                    if is_crim:
                        has_criminal = True
                        overall_has_criminal = True
                        rec_status = str(rec.get("case_status") or rec.get("status") or "").lower()
                        if any(term in rec_status for term in ("pending", "active", "hearing", "stage", "trial", "pre-trial")):
                            has_pending_crim = True
                    matches.append({
                        "id":                rec.get("cnr") or rec.get("diary_number") or str(rec.get("id")),
                        "cnr":               rec.get("cnr") or rec.get("diary_number") or "",
                        "party_name":        rec.get("party_name", ""),
                        "case_type":         rec.get("case_type") or rec.get("caseType") or ("Criminal Case" if is_crim else "Civil Proceeding"),
                        "acts_sections":     rec.get("acts_sections") or [],
                        "is_criminal":       is_crim,
                        "registration_date": str(rec.get("registration_date") or rec.get("date_of_registration") or ""),
                        "state_name":        rec.get("state_name", ""),
                        "district_name":     rec.get("district_name", ""),
                        "court_name":        rec.get("court_name", ""),
                        "source_index":      rec.get("source_index", ""),
                        "similarity":        confidence,
                        "disposal_is_final": rec.get("disposal_is_final", False),
                        "disposal_nature":   rec.get("disposal_nature", ""),
                        "case_number":       rec.get("case_number", ""),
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
        "total_matched":    sum(1 for r in results if r["total_quad_matches"] > 0),
        "total_aml_matches": total_aml_matches,
        "total_mca_matches": total_mca_matches,
        "total_dt_matches":  total_dt_matches,
        "results":          results,
        "court_type":       court_type,
        "threshold_pct":    round(threshold * 100, 1),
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

