"""
Unified Official Watch Dog AI PDF Report Generator.

Single source of truth for ALL server-side PDF reports across:
  1. Legal Advocate QC Verification Emails (Approve & Send / Re-send PDF Email)
  2. Enterprise Partner REST API v1 (POST /api/v1/partner/report/pdf)
  3. Pay-Per-Search Certified Downloads (GET /api/pay-per-search/reports/{id}/pdf)

Follows the exact layout of the Web Report Page (/report — LEGAL CASE ANALYTICS REPORT):
  Header -> Subject Strip -> Quad-Source Summary + Semicircular Composite Risk Gauge ->
  Executive Narrative -> 5 Color-Accented KPI Stat Cards -> Court Distribution Donut +
  Case Age Bar Chart -> Selected Legal Cases Table -> Detailed Court Record Dossiers ->
  MCA Corporate -> Global Sanctions / AML-PEP -> RBI Defaulters -> Tribunals (NGT) ->
  Conclusion & Risk Indicator Guide -> Comprehensive Search Coverage Matrix ->
  Digital Signature (if enabled) -> Legal Disclaimer & Watch Dog AI Verified Stamp.
"""

from __future__ import annotations

import io
import json
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as _xml_esc


def _parse_case_snapshot(raw_json: Optional[str]) -> Dict[str, Any]:
    if not raw_json:
        return {}
    if isinstance(raw_json, dict):
        return raw_json
    try:
        data = json.loads(raw_json)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fmt_field(val: Any, default: str = "N/A") -> str:
    if val is None:
        return default
    if isinstance(val, (list, tuple)):
        joined = ", ".join(str(x).strip() for x in val if x is not None and str(x).strip())
        return joined or default
    s = str(val).strip()
    return s if s and s.lower() not in ("none", "null", "nan", "-") else default


def _is_criminal_record(snap: Dict[str, Any], item: Optional[Dict[str, Any]] = None) -> bool:
    item = item or {}
    if snap.get("is_criminal") or item.get("is_criminal"):
        return True
    blob = " ".join([
        str(snap.get("case_type") or ""),
        str(snap.get("case_category") or ""),
        str(snap.get("case_number") or item.get("case_number") or ""),
        str(snap.get("party_name") or item.get("party_name") or ""),
        str(snap.get("under_acts") or snap.get("acts") or ""),
    ]).upper()
    for kw in ("CRIMINAL", "CRL", "IPC", "CRPC", "BNS", "BNSS", "FIR", "SESSIONS", "BAIL", "NDPS", "POCSO", "STATE OF", "STATE VS"):
        if kw in blob:
            return True
    return False


def generate_official_analytics_report_pdf(
    *,
    report_id: str,
    subject_name: str,
    records: List[Dict[str, Any]],
    requested_by: str = "Customer",
    organization: str = "Watch Dog AI",
    jurisdiction: str = "All India",
    clues: Optional[Dict[str, Any]] = None,
    branding: Optional[Dict[str, Any]] = None,
    # Pre-fetched Quad-Source data (if None & auto_screen_quad=True, will screen live)
    aml_matches: Optional[List[Dict[str, Any]]] = None,
    mca_matches: Optional[List[Dict[str, Any]]] = None,
    dt_defaulters: Optional[List[Dict[str, Any]]] = None,
    dt_tribunals: Optional[List[Dict[str, Any]]] = None,
    auto_screen_quad: bool = True,
    # Optional Legal Advocate QC Verification metadata
    is_qc_verified: bool = False,
    qc_progress: Optional[Dict[str, Any]] = None,
    approved_by: Optional[str] = None,
    admin_qa_notes: Optional[str] = None,
    search_id: Optional[str] = None,
) -> bytes:
    """
    Renders the unified official Watch Dog AI `LEGAL CASE ANALYTICS REPORT` PDF bytes.
    """
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    from reportlab.graphics.charts.piecharts import Pie
    from reportlab.graphics.shapes import Circle, Drawing, Line, String, Wedge
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        HRFlowable,
        Image as RLImage,
        KeepTogether,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    buf = io.BytesIO()
    req_code = report_id or "WD-REPORT"
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=13 * mm,
        rightMargin=13 * mm,
        topMargin=13 * mm,
        bottomMargin=13 * mm,
        title=f"Watch Dog AI — Legal Case Analytics Report ({req_code})",
        author="Watch Dog AI Verification & Compliance Desk",
    )

    styles = getSampleStyleSheet()
    navy = colors.HexColor("#1e40af")
    navy_dark = colors.HexColor("#1e3a8a")
    emerald = colors.HexColor("#10b981")
    orange = colors.HexColor("#f97316")
    cyan = colors.HexColor("#0284c7")
    red_col = colors.HexColor("#dc2626")
    amber_col = colors.HexColor("#d97706")
    slate_dark = colors.HexColor("#0f172a")
    slate_sub = colors.HexColor("#475569")
    border_col = colors.HexColor("#cbd5e1")
    bg_soft = colors.HexColor("#f8fafc")
    meta_bg = colors.HexColor("#eff6ff")

    s_title = ParagraphStyle("MainTitle", parent=styles["Normal"], fontSize=13, leading=16, textColor=slate_dark, fontName="Helvetica-Bold", alignment=1)
    s_brand = ParagraphStyle("Brand", parent=styles["Normal"], fontSize=11.5, leading=13.5, textColor=slate_dark, fontName="Helvetica-Bold")
    s_meta_r = ParagraphStyle("MetaR", parent=styles["Normal"], fontSize=7.4, leading=10, textColor=slate_sub, alignment=2)
    s_card_hdr = ParagraphStyle("CardHdr", parent=styles["Normal"], fontSize=8.2, leading=10.5, textColor=slate_dark, fontName="Helvetica-Bold", spaceAfter=4)
    s_h2 = ParagraphStyle("H2", parent=styles["Normal"], fontSize=9.6, leading=13, textColor=navy_dark, fontName="Helvetica-Bold", spaceBefore=9, spaceAfter=4, keepWithNext=True)
    s_cell = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=7.4, leading=9.8, textColor=slate_dark)
    s_cell_bold = ParagraphStyle("CellB", parent=styles["Normal"], fontSize=7.5, leading=9.8, textColor=slate_dark, fontName="Helvetica-Bold")
    s_cell_sub = ParagraphStyle("CellSub", parent=styles["Normal"], fontSize=7.0, leading=9.2, textColor=slate_sub)
    s_th = ParagraphStyle("TH", parent=styles["Normal"], fontSize=7.2, leading=9.5, textColor=colors.white, fontName="Helvetica-Bold")
    s_dossier_hdr = ParagraphStyle("DHdr", parent=styles["Normal"], fontSize=8.3, leading=11, textColor=colors.white, fontName="Helvetica-Bold")
    s_footer = ParagraphStyle("Footer", parent=styles["Normal"], fontSize=7.0, leading=9.6, textColor=slate_sub)

    # ── Run Quad-Source Screening if not pre-supplied (matching dashboard.html exact params) ──
    need_quad = auto_screen_quad and (aml_matches is None or mca_matches is None or dt_defaulters is None or dt_tribunals is None)
    subject_for_quad = str(subject_name or "").strip()
    if subject_for_quad.lower().startswith("batch:"):
        subject_for_quad = ""

    final_aml = list(aml_matches) if aml_matches is not None else []
    final_mca = list(mca_matches) if mca_matches is not None else []
    final_defs = list(dt_defaulters) if dt_defaulters is not None else []
    final_tribs = list(dt_tribunals) if dt_tribunals is not None else []
    os_category_counts: Dict[str, int] = {}

    if need_quad and subject_for_quad and len(subject_for_quad) >= 2:
        from concurrent.futures import ThreadPoolExecutor

        def _q_aml():
            try:
                from app.services.opensanctions_service import screen_subject
                res = screen_subject(name=subject_for_quad, country="in", min_score=0.72, size=15)
                return res or {}
            except Exception:
                return {}

        def _q_mca():
            try:
                from app.services.mca_service import screen_mca
                res = screen_mca(name=subject_for_quad, min_score=0.78, size=15)
                return (res or {}).get("matches") or []
            except Exception:
                return []

        def _q_dt():
            try:
                from app.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
                res = screen_defaulters_and_tribunals(name=subject_for_quad, limit=25)
                return ((res or {}).get("defaulters") or [], (res or {}).get("tribunals") or [])
            except Exception:
                return ([], [])

        with ThreadPoolExecutor(max_workers=3) as pool:
            f1 = pool.submit(_q_aml) if aml_matches is None else None
            f2 = pool.submit(_q_mca) if mca_matches is None else None
            f3 = pool.submit(_q_dt) if (dt_defaulters is None or dt_tribunals is None) else None
            if f1 is not None:
                try:
                    aml_res = f1.result(timeout=20.0)
                    final_aml = aml_res.get("matches") or []
                    os_category_counts = aml_res.get("category_counts") or {}
                except Exception:
                    pass
            if f2 is not None:
                try:
                    final_mca = f2.result(timeout=20.0)
                except Exception:
                    pass
            if f3 is not None:
                try:
                    d_res, t_res = f3.result(timeout=20.0)
                    if dt_defaulters is None:
                        final_defs = d_res
                    if dt_tribunals is None:
                        final_tribs = t_res
                except Exception:
                    pass

    # Derive category_counts from final_aml if pre-supplied without category_counts
    if final_aml and not os_category_counts:
        for m in final_aml:
            cats = m.get("categories") or []
            if isinstance(cats, str):
                cats = [cats]
            if not cats and m.get("category"):
                cats = [str(m.get("category"))]
            for c in cats:
                ck = str(c).strip().lower()
                if "sanction" in ck:
                    os_category_counts["sanctions"] = os_category_counts.get("sanctions", 0) + 1
                if "pep" in ck:
                    os_category_counts["peps"] = os_category_counts.get("peps", 0) + 1
                if "crime" in ck or "wanted" in ck or "warrant" in ck:
                    os_category_counts["crime"] = os_category_counts.get("crime", 0) + 1
                if "debar" in ck:
                    os_category_counts["debarment"] = os_category_counts.get("debarment", 0) + 1

    # ── Compute Court Analytics & Composite Risk Score (matching dashboard.html) ──
    items = records or []
    prog = qc_progress or {}
    total_cnt = int(prog.get("total_cases", len(items)))
    conf_cnt = int(prog.get("confirmed_count", len(items) if not is_qc_verified else 0))
    fp_cnt = int(prog.get("false_positive_count", 0))
    inc_cnt = int(prog.get("inconclusive_count", 0))

    court_buckets = {"Supreme Court": 0, "High Court": 0, "District Court": 0}
    year_counts: Dict[int, int] = {}
    pending_all = 0
    disposed_all = 0
    criminal_active = 0
    pending_active = 0
    active_match_count = 0

    for it in items:
        snap = _parse_case_snapshot(it.get("raw_case_json") or it.get("case_snapshot_json") or it)
        verdict_val = (it.get("verdict") or ("confirmed_match" if not is_qc_verified else "pending")).lower()
        is_crim = _is_criminal_record(snap, it)
        st_str = str(snap.get("case_status") or snap.get("status") or it.get("case_status") or "").lower()
        is_disp = ("dispos" in st_str) or ("decid" in st_str) or ("closed" in st_str) or ("final" in st_str)
        if is_disp:
            disposed_all += 1
        else:
            pending_all += 1

        if (not is_qc_verified) or (verdict_val == "confirmed_match"):
            active_match_count += 1
            if is_crim:
                criminal_active += 1
            if not is_disp:
                pending_active += 1

        lvl = str(snap.get("court_level") or snap.get("source") or snap.get("court_type") or it.get("court_name") or "").lower()
        cnr_chk = str(it.get("cnr") or snap.get("cnr") or "").upper()
        if "supreme" in lvl:
            court_buckets["Supreme Court"] += 1
        elif "high" in lvl or cnr_chk.startswith("HC"):
            court_buckets["High Court"] += 1
        else:
            court_buckets["District Court"] += 1

        yr = None
        for y_src in (snap.get("filing_date"), snap.get("date_of_filing"), snap.get("registration_date"), snap.get("case_year"), snap.get("filing_year")):
            if not y_src:
                continue
            for tok in str(y_src).replace("/", "-").split("-"):
                if len(tok) == 4 and tok.isdigit():
                    y_int = int(tok)
                    if 1950 <= y_int <= 2035:
                        yr = y_int
                        break
            if yr:
                break
        if yr:
            year_counts[yr] = year_counts.get(yr, 0) + 1

    courts_involved_cnt = sum(1 for v in court_buckets.values() if v > 0)
    oldest_year = str(min(year_counts.keys())) if year_counts else "N/A"

    # Exact Composite Risk Score formula from dashboard.html (0-100)
    aml_count = len(final_aml)
    mca_count = len(final_mca)
    defaulter_count = len(final_defs)
    tribunal_count = len(final_tribs)
    civil_active = max(0, active_match_count - criminal_active)
    has_sanction_or_crime = (
        int(os_category_counts.get("sanctions", 0)) > 0
        or int(os_category_counts.get("crime", 0)) > 0
        or int(os_category_counts.get("debarment", 0)) > 0
    )
    has_pep = int(os_category_counts.get("peps", 0)) > 0

    risk_score = 0
    if criminal_active > 0 or has_sanction_or_crime or defaulter_count > 0:
        risk_score = min(
            98,
            58
            + criminal_active * 7
            + (18 if has_sanction_or_crime else 0)
            + (min(20, 12 + defaulter_count * 2) if defaulter_count > 0 else 0)
            + min(12, mca_count * 3)
            + (5 if has_pep else 0),
        )
    elif mca_count > 0 or has_pep or civil_active > 0 or tribunal_count > 0:
        risk_score = min(
            60,
            18
            + pending_active * 6
            + min(15, mca_count * 4)
            + min(12, tribunal_count * 4)
            + (10 if has_pep else 0),
        )
    if is_qc_verified and inc_cnt > 0 and risk_score < 26:
        risk_score = 28
    risk_score = max(0, min(100, risk_score))

    if risk_score >= 61:
        risk_label, risk_hex, risk_bg = "HIGH RISK — RED", "#dc2626", "#fef2f2"
        reasons = []
        if criminal_active > 0:
            reasons.append(f"{criminal_active} Criminal")
        if defaulter_count > 0:
            reasons.append(f"{defaulter_count} Defaulter")
        if aml_count > 0:
            reasons.append(f"{aml_count} AML/PEP")
        if mca_count > 0:
            reasons.append(f"{mca_count} MCA")
        risk_sub = " · ".join(reasons) or "Adverse Record"
    elif risk_score >= 26:
        risk_label, risk_hex, risk_bg = "MODERATE RISK — AMBER", "#d97706", "#fffbeb"
        risk_sub = f"{active_match_count} Civil · {tribunal_count} Tribunal"
    else:
        risk_label, risk_hex, risk_bg = "NO RISK — GREEN", "#10b981", "#ecfdf5"
        risk_sub = "No Adverse Record Found"

    story = []

    # ── 1. Official Watch Dog AI Report Header (matching dashboard.html .top-nav) ──
    b_info = (branding or {}).get("branding") or {}
    is_wl = bool((branding or {}).get("is_enterprise_whitelabel")) or bool(b_info.get("enable_whitelabel"))
    brand_title = (b_info.get("brand_name") or "").strip() if is_wl else "WATCH DOG AI"
    if not brand_title:
        brand_title = "WATCH DOG AI"
    brand_sub = (
        (b_info.get("brand_subtitle") or "PERSON & GLOBAL CHECK").strip()
        if is_wl
        else "PERSON & GLOBAL CHECK"
    )

    brand_html = f"<b>{_xml_esc(brand_title)}</b>" if is_wl else "<b>WATCH DOG <font color='#1e40af'>AI</font></b>"
    left_text = Paragraph(f"{brand_html}<br/><font size='6.2' color='#64748b'><b>{_xml_esc(brand_sub.upper())}</b></font>", s_brand)
    logo_path = b_info.get("logo_path") if is_wl else None
    if not logo_path or not os.path.isfile(str(logo_path)):
        default_logo = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "frontend", "assets", "watchdog-icon-sm.png")
        )
        logo_path = default_logo if os.path.isfile(default_logo) else None

    left_header = left_text
    if logo_path and os.path.isfile(str(logo_path)):
        try:
            img = RLImage(logo_path, width=10 * mm, height=10 * mm, kind="proportional")
            left_header = Table([[img, left_text]], colWidths=[12 * mm, 44 * mm])
            left_header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        except Exception:
            pass

    ist_tz = timezone(timedelta(hours=5, minutes=30))
    now_str = datetime.now(ist_tz).strftime("%d %b %Y, %I:%M %p IST")
    subtitle_line = "ADVOCATE QC VERIFIED • QUAD-SOURCE DUE DILIGENCE" if is_qc_verified else "QUAD-SOURCE LEGAL, AML &amp; MCA DUE DILIGENCE"
    center_title = Paragraph(
        f"<b>LEGAL CASE ANALYTICS REPORT</b><br/>"
        f"<font size='6.8' color='#475569'>{subtitle_line}</font>",
        s_title,
    )
    meta_r_lines = [
        f"<b>Report ID:</b> <font color='#1e40af'>{_xml_esc(req_code)}</font>",
        f"<b>Generated:</b> {_xml_esc(now_str)}",
    ]
    if is_qc_verified:
        meta_r_lines.append(f"<b>QC Head:</b> {_xml_esc(approved_by or 'Watch Dog AI Legal Desk')}")
    elif search_id:
        meta_r_lines.append(f"<b>Search ID:</b> {_xml_esc(search_id)}")
    right_header = Paragraph("<br/>".join(meta_r_lines), s_meta_r)

    header_tbl = Table([[left_header, center_title, right_header]], colWidths=[56 * mm, 74 * mm, 54 * mm])
    header_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, 0), 1.4, navy),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.append(header_tbl)
    story.append(Spacer(1, 3.5 * mm))

    # Subject Metadata Strip
    clue_str = " • ".join(f"{k.replace('_', ' ').title()}: {v}" for k, v in (clues or {}).items() if v) or "None provided"
    subject_display = subject_name or "Legal Verification"
    verif_method = "Advocate Cross-Verified (eCourts)" if is_qc_verified else "Automated Quad-Source Screening"

    subj_strip = Table(
        [[
            Paragraph(f"<b>Searched Subject:</b> <font color='#1e40af'><b>{_xml_esc(subject_display)}</b></font>", s_cell),
            Paragraph(f"<b>Jurisdiction:</b> {_xml_esc(jurisdiction or 'All India')}", s_cell),
            Paragraph(f"<b>Requested By:</b> {_xml_esc(requested_by or 'Customer')}", s_cell),
        ], [
            Paragraph(f"<b>Organization:</b> {_xml_esc(organization or 'Watch Dog AI')}", s_cell_sub),
            Paragraph(f"<b>Identity Clues Checked:</b> {_xml_esc(clue_str)}", s_cell_sub),
            Paragraph(f"<b>Verification:</b> {verif_method}", s_cell_sub),
        ]],
        colWidths=[68 * mm, 58 * mm, 58 * mm],
    )
    subj_strip.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), bg_soft),
        ("BOX", (0, 0), (-1, -1), 0.7, border_col),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(subj_strip)
    story.append(Spacer(1, 3.5 * mm))

    # ── 2. Quad-Source Verification Summary + Composite Risk Score Gauge ──
    if is_qc_verified:
        court_sum_txt = (
            f"<b>{total_cnt}</b> Verified — "
            f"<font color='#dc2626'><b>{conf_cnt} Confirmed</b></font> "
            f"({criminal_active} Criminal, {pending_active} Pending) • "
            f"<font color='#059669'><b>{fp_cnt} Ruled Out</b></font>"
        )
    else:
        court_sum_txt = (
            f"<b>{total_cnt}</b> Record(s) Matched "
            f"({criminal_active} Criminal, {pending_all} Pending, {disposed_all} Disposed)"
            if total_cnt
            else "<font color='#059669'><b>Clear</b></font> — No Indian Court records matched"
        )

    aml_sum_txt = (
        f"<font color='#dc2626'><b>{len(final_aml)} Match(es) Found</b></font> across Global Watchlists"
        if final_aml
        else "<font color='#059669'><b>Clear</b></font> — No Global Sanctions / AML / PEP matches"
    )
    mca_sum_txt = (
        f"<font color='#d97706'><b>{len(final_mca)} Record(s) Found</b></font> in MCA Corporate Registry"
        if final_mca
        else "<font color='#059669'><b>Clear</b></font> — No MCA Disqualified Director / Defaulter hits"
    )
    dt_sum_txt = (
        f"<font color='#dc2626'><b>{len(final_defs)} Defaulter(s), {len(final_tribs)} Tribunal(s)</b></font>"
        if (final_defs or final_tribs)
        else "<font color='#059669'><b>Clear</b></font> — No RBI Wilful Defaulter or Tribunal hits"
    )

    quad_tbl = Table(
        [
            [Paragraph("<b>QUAD-SOURCE VERIFICATION SUMMARY</b>", s_card_hdr), ""],
            [Paragraph("<b>INDIAN COURTS</b>", ParagraphStyle("QL", parent=s_cell_bold, fontSize=6.8, textColor=navy)), Paragraph(court_sum_txt, s_cell)],
            [Paragraph("<b>GLOBAL AML / PEP</b>", ParagraphStyle("QL", parent=s_cell_bold, fontSize=6.8, textColor=navy)), Paragraph(aml_sum_txt, s_cell)],
            [Paragraph("<b>MCA CORPORATE</b>", ParagraphStyle("QL", parent=s_cell_bold, fontSize=6.8, textColor=navy)), Paragraph(mca_sum_txt, s_cell)],
            [Paragraph("<b>RBI &amp; TRIBUNALS</b>", ParagraphStyle("QL", parent=s_cell_bold, fontSize=6.8, textColor=navy)), Paragraph(dt_sum_txt, s_cell)],
        ],
        colWidths=[34 * mm, 82 * mm],
    )
    quad_tbl.setStyle(TableStyle([
        ("SPAN", (0, 0), (1, 0)),
        ("BACKGROUND", (0, 0), (1, 0), colors.white),
        ("BACKGROUND", (0, 1), (0, -1), meta_bg),
        ("BOX", (0, 0), (-1, -1), 0.7, border_col),
        ("INNERGRID", (0, 1), (-1, -1), 0.35, colors.HexColor("#e2e8f0")),
        ("LINEBELOW", (0, 0), (1, 0), 0.6, border_col),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 4.5),
    ]))

    def _build_risk_gauge(score: int, label: str, hex_col: str) -> Drawing:
        d = Drawing(168, 96)
        cx, cy, r_out, r_in = 84, 38, 50, 32
        d.add(Wedge(cx, cy, r_out, 135, 180, fillColor=colors.HexColor("#10b981"), strokeColor=colors.white, strokeWidth=1))
        d.add(Wedge(cx, cy, r_out, 72, 135, fillColor=colors.HexColor("#f59e0b"), strokeColor=colors.white, strokeWidth=1))
        d.add(Wedge(cx, cy, r_out, 0, 72, fillColor=colors.HexColor("#ef4444"), strokeColor=colors.white, strokeWidth=1))
        d.add(Wedge(cx, cy, r_in, 0, 180, fillColor=colors.white, strokeColor=colors.white, strokeWidth=0))
        angle_deg = 180.0 - (max(0, min(100, score)) / 100.0) * 180.0
        rad = math.radians(angle_deg)
        nx = cx + (r_out - 5) * math.cos(rad)
        ny = cy + (r_out - 5) * math.sin(rad)
        d.add(Line(cx, cy, nx, ny, strokeColor=colors.HexColor("#0f172a"), strokeWidth=2.2))
        d.add(Circle(cx, cy, 4.5, fillColor=colors.HexColor("#0f172a"), strokeColor=colors.white, strokeWidth=1.2))
        d.add(String(cx - r_out + 2, cy - 10, "0", fontName="Helvetica", fontSize=6.5, fillColor=slate_sub, textAnchor="middle"))
        d.add(String(cx + r_out - 2, cy - 10, "100", fontName="Helvetica", fontSize=6.5, fillColor=slate_sub, textAnchor="middle"))
        d.add(String(cx, 20, f"{score} / 100", fontName="Helvetica-Bold", fontSize=11.5, fillColor=colors.HexColor("#0f172a"), textAnchor="middle"))
        d.add(String(cx, 7, label, fontName="Helvetica-Bold", fontSize=8.2, fillColor=colors.HexColor(hex_col), textAnchor="middle"))
        return d

    gauge_box = Table(
        [
            [Paragraph("<b>COMPOSITE RISK SCORE</b>", ParagraphStyle("GH", parent=s_card_hdr, alignment=1))],
            [_build_risk_gauge(risk_score, risk_label, risk_hex)],
        ],
        colWidths=[64 * mm],
    )
    gauge_box.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.7, border_col),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    overview_tbl = Table([[quad_tbl, "", gauge_box]], colWidths=[116 * mm, 4 * mm, 64 * mm])
    overview_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(overview_tbl)
    story.append(Spacer(1, 3 * mm))

    # Executive Narrative Summary
    if is_qc_verified:
        narrative = (
            f"This Advocate-Verified Legal Case Analytics Report for <b>{_xml_esc(subject_display)}</b> covers "
            f"<b>{total_cnt}</b> Indian judicial record(s) across <b>{courts_involved_cnt}</b> court tier(s) "
            f"(<b>{conf_cnt}</b> Confirmed Match(es), <b>{fp_cnt}</b> False Positive(s) Ruled Out, <b>{inc_cnt}</b> Inconclusive; "
            f"<b>{pending_all}</b> Pending, <b>{disposed_all}</b> Disposed), combined with live screening across "
            f"Global Sanctions / AML-PEP ({len(final_aml)} hit(s)), MCA Corporate Registry ({len(final_mca)} hit(s)), "
            f"and RBI Wilful Defaulters &amp; Tribunals ({len(final_defs) + len(final_tribs)} hit(s)). "
            f"Overall Composite Risk Rating: <font color='{risk_hex}'><b>{risk_label} ({risk_score}/100)</b></font>."
        )
    else:
        narrative = (
            f"This Legal Case Analytics Report for <b>{_xml_esc(subject_display)}</b> covers "
            f"<b>{total_cnt}</b> Indian judicial record(s) across <b>{courts_involved_cnt}</b> court tier(s) "
            f"(<b>{pending_all}</b> Pending, <b>{disposed_all}</b> Disposed), combined with live screening across "
            f"Global Sanctions / AML-PEP ({len(final_aml)} hit(s)), MCA Corporate Registry ({len(final_mca)} hit(s)), "
            f"and RBI Wilful Defaulters &amp; Tribunals ({len(final_defs) + len(final_tribs)} hit(s)). "
            f"Overall Composite Risk Rating: <font color='{risk_hex}'><b>{risk_label} ({risk_score}/100)</b></font>."
        )
    story.append(Paragraph(narrative, ParagraphStyle("Narr", parent=s_cell, fontSize=7.8, leading=11, textColor=slate_sub)))
    story.append(Spacer(1, 3 * mm))

    # ── 3. Five KPI Stat Cards Row ──
    def _kpi_cell(title: str, val: str, sub: str, val_hex: str = "#0f172a") -> Paragraph:
        return Paragraph(
            f"<font size='6.2' color='#64748b'><b>{title}</b></font><br/>"
            f"<font size='12.5' color='{val_hex}'><b>{val}</b></font><br/>"
            f"<font size='6.0' color='#64748b'>{sub}</font>",
            ParagraphStyle("KC", alignment=1, leading=11.5),
        )

    c1_title = "TOTAL VERIFIED" if is_qc_verified else "TOTAL CASES"
    c1_sub = f"{conf_cnt} Confirmed • {fp_cnt} Ruled Out" if is_qc_verified else "All Matched Cases"

    kpi_tbl = Table(
        [[
            _kpi_cell(c1_title, str(total_cnt), c1_sub, "#1e40af"),
            _kpi_cell("PENDING CASES", str(pending_all), "Awaiting Resolution", "#f97316"),
            _kpi_cell("DISPOSED CASES", str(disposed_all), "Fully Disposed", "#10b981"),
            _kpi_cell("COURTS INVOLVED", str(courts_involved_cnt), f"SC:{court_buckets['Supreme Court']} HC:{court_buckets['High Court']} DC:{court_buckets['District Court']}", "#0284c7"),
            _kpi_cell("RISK PROFILE", risk_label.split(" — ")[0], _xml_esc(risk_sub[:28]), risk_hex),
        ]],
        colWidths=[36.8 * mm] * 5,
    )
    kpi_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (3, 0), colors.white),
        ("BACKGROUND", (4, 0), (4, 0), colors.HexColor(risk_bg)),
        ("BOX", (0, 0), (-1, -1), 0.7, border_col),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, border_col),
        ("LINEBELOW", (0, 0), (0, 0), 2.5, navy),
        ("LINEBELOW", (1, 0), (1, 0), 2.5, orange),
        ("LINEBELOW", (2, 0), (2, 0), 2.5, emerald),
        ("LINEBELOW", (3, 0), (3, 0), 2.5, cyan),
        ("LINEBELOW", (4, 0), (4, 0), 2.5, colors.HexColor(risk_hex)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(kpi_tbl)
    story.append(Spacer(1, 3.5 * mm))

    # ── 4. Visual Analytics Charts Row (Court Distribution Donut + Case Age Bar Chart) ──
    def _build_court_donut() -> Drawing:
        d = Drawing(115, 84)
        vals = [court_buckets["Supreme Court"], court_buckets["High Court"], court_buckets["District Court"]]
        if sum(vals) == 0:
            d.add(Circle(44, 42, 30, fillColor=colors.HexColor("#e2e8f0"), strokeColor=colors.white))
            d.add(Circle(44, 42, 16, fillColor=colors.white, strokeColor=colors.white))
            d.add(String(44, 39, "0", fontName="Helvetica-Bold", fontSize=10, fillColor=slate_sub, textAnchor="middle"))
            return d
        pie = Pie()
        pie.x = 12
        pie.y = 10
        pie.width = 64
        pie.height = 64
        pie.data = vals
        pie.slices[0].fillColor = colors.HexColor("#2563eb")
        pie.slices[1].fillColor = colors.HexColor("#10b981")
        pie.slices[2].fillColor = colors.HexColor("#f97316")
        pie.slices.strokeColor = colors.white
        pie.slices.strokeWidth = 1.2
        d.add(pie)
        d.add(Circle(44, 42, 17, fillColor=colors.white, strokeColor=colors.white))
        d.add(String(44, 40, str(sum(vals)), fontName="Helvetica-Bold", fontSize=10.5, fillColor=slate_dark, textAnchor="middle"))
        d.add(String(44, 31, "Cases", fontName="Helvetica", fontSize=6, fillColor=slate_sub, textAnchor="middle"))
        return d

    tot_for_pct = max(1, sum(court_buckets.values()))
    legend_html = (
        f"<font color='#2563eb'>■</font> <b>Supreme Court</b><br/>"
        f"<font size='6.8' color='#64748b'>&nbsp;&nbsp;&nbsp;{court_buckets['Supreme Court']} Case(s) ({round(court_buckets['Supreme Court']*100/tot_for_pct)}%)</font><br/><br/>"
        f"<font color='#10b981'>■</font> <b>High Court</b><br/>"
        f"<font size='6.8' color='#64748b'>&nbsp;&nbsp;&nbsp;{court_buckets['High Court']} Case(s) ({round(court_buckets['High Court']*100/tot_for_pct)}%)</font><br/><br/>"
        f"<font color='#f97316'>■</font> <b>District Court</b><br/>"
        f"<font size='6.8' color='#64748b'>&nbsp;&nbsp;&nbsp;{court_buckets['District Court']} Case(s) ({round(court_buckets['District Court']*100/tot_for_pct)}%)</font>"
    )
    donut_inner = Table([[_build_court_donut(), Paragraph(legend_html, s_cell)]], colWidths=[38 * mm, 48 * mm])
    donut_inner.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))

    court_chart_card = Table(
        [
            [Paragraph("<b>COURT DISTRIBUTION</b>", s_card_hdr)],
            [donut_inner],
            [Paragraph(f"<font size='7' color='#475569'><b>TOTAL COURTS INVOLVED:</b></font> <font size='8' color='#1e40af'><b>{courts_involved_cnt}</b></font>", ParagraphStyle("CF", alignment=1))],
        ],
        colWidths=[90 * mm],
    )
    court_chart_card.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.7, border_col),
        ("BACKGROUND", (0, 2), (0, 2), bg_soft),
        ("LINEABOVE", (0, 2), (0, 2), 0.5, border_col),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))

    def _build_age_barchart() -> Drawing:
        d = Drawing(240, 84)
        cur_yr = datetime.now(ist_tz).year
        b_0_2 = sum(c for y, c in year_counts.items() if y >= cur_yr - 2)
        b_2_5 = sum(c for y, c in year_counts.items() if cur_yr - 5 <= y < cur_yr - 2)
        b_5_10 = sum(c for y, c in year_counts.items() if cur_yr - 10 <= y < cur_yr - 5)
        b_10p = sum(c for y, c in year_counts.items() if y < cur_yr - 10)
        vals = [b_0_2, b_2_5, b_5_10, b_10p]
        if sum(vals) == 0:
            d.add(String(120, 42, "No filing year data available", fontName="Helvetica", fontSize=7.5, fillColor=slate_sub, textAnchor="middle"))
            return d
        bc = VerticalBarChart()
        bc.x = 24
        bc.y = 20
        bc.height = 56
        bc.width = 205
        bc.data = [vals]
        bc.categoryAxis.categoryNames = [
            f"0-2 Yrs\n({cur_yr-2}-{cur_yr})",
            f"2-5 Yrs\n({cur_yr-5}-{cur_yr-3})",
            f"5-10 Yrs\n({cur_yr-10}-{cur_yr-6})",
            f"10+ Yrs\n(<={cur_yr-11})",
        ]
        bc.categoryAxis.labels.fontSize = 6.0
        bc.categoryAxis.labels.fillColor = slate_sub
        bc.valueAxis.valueMin = 0
        bc.valueAxis.valueMax = max(2, max(vals) + 1)
        bc.valueAxis.valueStep = max(1, (bc.valueAxis.valueMax // 4) or 1)
        bc.valueAxis.labels.fontSize = 6.5
        bc.valueAxis.labels.fillColor = slate_sub
        bc.bars[0].fillColor = colors.HexColor("#2563eb")
        bc.bars[0].strokeColor = navy_dark
        d.add(bc)
        return d

    age_chart_card = Table(
        [
            [Paragraph("<b>CASE AGE ANALYSIS (BY FILING YEAR)</b>", s_card_hdr)],
            [_build_age_barchart()],
            [Paragraph(f"<font size='7' color='#475569'><b>OLDEST CASE SINCE:</b></font> <font size='8' color='#1e40af'><b>{oldest_year}</b></font>", ParagraphStyle("AF", alignment=1))],
        ],
        colWidths=[90 * mm],
    )
    age_chart_card.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.7, border_col),
        ("BACKGROUND", (0, 2), (0, 2), bg_soft),
        ("LINEABOVE", (0, 2), (0, 2), 0.5, border_col),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))

    charts_row = Table([[court_chart_card, "", age_chart_card]], colWidths=[90 * mm, 4 * mm, 90 * mm])
    charts_row.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(charts_row)
    story.append(Spacer(1, 3 * mm))

    # ── 4.5 Litigation Timeline + Case Journey Overview Row (matching dashboard.html) ──
    def _build_timeline_drawing() -> Drawing:
        d = Drawing(242, 66)
        sorted_yrs = sorted(year_counts.keys())[-6:]
        if not sorted_yrs:
            d.add(String(121, 33, "No filing year timeline data", fontName="Helvetica", fontSize=7.2, fillColor=slate_sub, textAnchor="middle"))
            return d
        d.add(Line(18, 36, 224, 36, strokeColor=border_col, strokeWidth=1.2))
        n = len(sorted_yrs)
        ring_cols = [navy, cyan, emerald, orange, red_col, amber_col]
        for idx_y, y_val in enumerate(sorted_yrs):
            cx = 121 if n == 1 else (28 + idx_y * (186.0 / (n - 1)))
            col = ring_cols[idx_y % len(ring_cols)]
            d.add(Circle(cx, 36, 13, fillColor=colors.white, strokeColor=col, strokeWidth=1.6))
            d.add(String(cx, 33.5, str(y_val), fontName="Helvetica-Bold", fontSize=7.0, fillColor=slate_dark, textAnchor="middle"))
            d.add(Circle(cx, 17, 2.2, fillColor=col, strokeColor=col))
            cnt_y = year_counts[y_val]
            d.add(String(cx, 6, f"{cnt_y} Case{'s' if cnt_y != 1 else ''}", fontName="Helvetica", fontSize=6.4, fillColor=slate_sub, textAnchor="middle"))
        return d

    def _build_journey_drawing() -> Drawing:
        d = Drawing(242, 66)
        steps = [
            ("Filed", total_cnt, navy),
            ("Hearings", total_cnt, cyan),
            ("Arguments", total_cnt, emerald),
            ("Pending", pending_all, orange),
        ]
        xs = [30, 90, 150, 210]
        for idx_s, (lbl, val, col) in enumerate(steps):
            cx = xs[idx_s]
            d.add(Circle(cx, 40, 14, fillColor=bg_soft, strokeColor=col, strokeWidth=1.6))
            d.add(String(cx, 37, str(val), fontName="Helvetica-Bold", fontSize=9.5, fillColor=col, textAnchor="middle"))
            d.add(String(cx, 16, lbl, fontName="Helvetica", fontSize=6.8, fillColor=slate_sub, textAnchor="middle"))
            if idx_s < len(steps) - 1:
                d.add(String(cx + 30, 38, "->", fontName="Helvetica-Bold", fontSize=8.5, fillColor=border_col, textAnchor="middle"))
        return d

    tl_card = Table(
        [
            [Paragraph("<b>LITIGATION TIMELINE (BY FILING YEAR)</b>", s_card_hdr)],
            [_build_timeline_drawing()],
        ],
        colWidths=[90 * mm],
    )
    tl_card.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.7, border_col), ("PADDING", (0, 0), (-1, -1), 5)]))

    jr_card = Table(
        [
            [Paragraph("<b>CASE JOURNEY OVERVIEW</b>", s_card_hdr)],
            [_build_journey_drawing()],
        ],
        colWidths=[90 * mm],
    )
    jr_card.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.7, border_col), ("PADDING", (0, 0), (-1, -1), 5)]))

    tl_jr_row = Table([[tl_card, "", jr_card]], colWidths=[90 * mm, 4 * mm, 90 * mm])
    tl_jr_row.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(tl_jr_row)

    if admin_qa_notes:
        story.append(Spacer(1, 3 * mm))
        qa_tbl = Table(
            [[Paragraph(f"<b>Legal QC Head Sign-Off Remarks:</b> {_xml_esc(admin_qa_notes)}", s_cell)]],
            colWidths=[184 * mm],
        )
        qa_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")),
            ("BOX", (0, 0), (-1, -1), 0.7, emerald),
            ("PADDING", (0, 0), (-1, -1), 5.5),
        ]))
        story.append(qa_tbl)

    verdict_colors = {
        "confirmed_match": ("#dc2626", "CONFIRMED MATCH", "#fef2f2", "#991b1b"),
        "false_positive": ("#059669", "FALSE POSITIVE (RULED OUT)", "#ecfdf5", "#065f46"),
        "inconclusive": ("#d97706", "INCONCLUSIVE", "#fffbeb", "#92400e"),
        "pending": ("#475569", "PENDING", "#f8fafc", "#334155"),
    }

    # ── 5. Selected Legal Cases Table ──
    sec5_title = "SELECTED &amp; ADVOCATE-VERIFIED LEGAL CASES" if is_qc_verified else "SELECTED LEGAL CASES"
    story.append(Paragraph(sec5_title, s_h2))
    if not items:
        clear_ct = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No Indian Court litigation records were matched for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_ct.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_ct)
    else:
        last_col_hdr = "QC Verdict" if is_qc_verified else "Similarity"
        ledger_data = [[
            Paragraph("#", s_th),
            Paragraph("Case Number / CNR", s_th),
            Paragraph("Party Name", s_th),
            Paragraph("Case Type", s_th),
            Paragraph("Filing Date", s_th),
            Paragraph("Status", s_th),
            Paragraph("Court Type", s_th),
            Paragraph(last_col_hdr, s_th),
        ]]
        for idx, it in enumerate(items[:250], start=1):
            snap = _parse_case_snapshot(it.get("raw_case_json") or it.get("case_snapshot_json") or it)
            party = _fmt_field(it.get("party_name") or snap.get("party_name") or it.get("subject_name") or snap.get("petitioner"))
            cnr = _fmt_field(it.get("cnr") or snap.get("cnr") or it.get("case_number") or snap.get("case_number"))
            ctype = _fmt_field(snap.get("case_type") or ("Criminal" if _is_criminal_record(snap, it) else "Civil"))
            fdate = _fmt_field(snap.get("filing_date") or snap.get("date_of_filing") or snap.get("registration_date"), "N/A")
            status_str = _fmt_field(snap.get("case_status") or snap.get("status") or it.get("case_status"), "Recorded")
            lvl = str(snap.get("court_level") or snap.get("source") or snap.get("court_type") or "").lower()
            c_tier = "Supreme Court" if "supreme" in lvl else ("High Court" if ("high" in lvl or cnr.upper().startswith("HC")) else "District Court")

            if is_qc_verified:
                v_key = (it.get("verdict") or "pending").lower()
                v_hex, v_label, _, _ = verdict_colors.get(v_key, ("#475569", v_key.upper(), "#f8fafc", "#334155"))
                short_verdict = "CONFIRMED" if v_key == "confirmed_match" else ("RULED OUT" if v_key == "false_positive" else v_label)
                last_cell = Paragraph(f"<font color='{v_hex}'><b>{short_verdict}</b></font>", s_cell_bold)
            else:
                sim_val = it.get("similarity_score") or snap.get("similarity_score") or snap.get("score")
                try:
                    sim_txt = f"{round(float(sim_val), 1)}%" if sim_val is not None else "Matched"
                except Exception:
                    sim_txt = _fmt_field(sim_val, "Matched")
                last_cell = Paragraph(f"<font color='#1e40af'><b>{_xml_esc(sim_txt)}</b></font>", s_cell_bold)

            ledger_data.append([
                Paragraph(str(idx), ParagraphStyle("SN", parent=s_cell_bold, alignment=1)),
                Paragraph(_xml_esc(cnr[:24]), s_cell),
                Paragraph(_xml_esc(party[:180]), s_cell_bold),
                Paragraph(_xml_esc(ctype[:18]), s_cell_sub),
                Paragraph(_xml_esc(fdate[:12]), s_cell_sub),
                Paragraph(_xml_esc(status_str[:18]), s_cell_sub),
                Paragraph(_xml_esc(c_tier), s_cell_sub),
                last_cell,
            ])

        ledger_tbl = Table(ledger_data, colWidths=[9 * mm, 28 * mm, 45 * mm, 19 * mm, 18 * mm, 19 * mm, 22 * mm, 24 * mm], repeatRows=1)
        ledger_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), navy),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
            ("BOX", (0, 0), (-1, -1), 0.6, border_col),
            ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#e2e8f0")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 3.8),
        ]))
        story.append(ledger_tbl)

        # ── 6. Detailed Court Record Dossiers ──
        sec6_title = "DETAILED COURT RECORD DOSSIERS &amp; ADVOCATE VERIFICATION" if is_qc_verified else "DETAILED COURT RECORD DOSSIERS"
        sec6_heading_para = Paragraph(sec6_title, s_h2)

        for idx, it in enumerate(items[:100], start=1):
            snap = _parse_case_snapshot(it.get("raw_case_json") or it.get("case_snapshot_json") or it)
            if is_qc_verified:
                v_key = (it.get("verdict") or "pending").lower()
                v_hex, v_label, v_bg, v_hdr_bg = verdict_colors.get(v_key, ("#475569", v_key.upper(), "#f8fafc", "#334155"))
            else:
                is_c = _is_criminal_record(snap, it)
                v_hex, v_label, v_bg, v_hdr_bg = ("#dc2626", "CRIMINAL CASE", "#fef2f2", "#991b1b") if is_c else ("#1e40af", "CIVIL / COURT RECORD", "#eff6ff", "#1e3a8a")

            party_title = _fmt_field(it.get("party_name") or snap.get("party_name") or it.get("subject_name"), "Court Case Record")
            cnr_val = _fmt_field(it.get("cnr") or snap.get("cnr"))
            case_no = _fmt_field(snap.get("case_number") or it.get("case_number") or snap.get("registration_number"))
            case_type = _fmt_field(snap.get("case_type") or snap.get("case_category") or ("Criminal" if _is_criminal_record(snap, it) else "Civil"))
            case_year = _fmt_field(snap.get("case_year") or snap.get("filing_year") or snap.get("reg_year"))
            court_level = _fmt_field(snap.get("court_level") or snap.get("source") or snap.get("court_type"), "Indian Court")
            court_name = _fmt_field(it.get("court_name") or snap.get("court_name"))
            state_dist = " / ".join(p for p in [
                _fmt_field(it.get("district_name") or snap.get("district_name"), ""),
                _fmt_field(it.get("state_name") or snap.get("state_name"), ""),
            ] if p) or "N/A"
            judge_name = _fmt_field(snap.get("judge_name") or snap.get("judge") or snap.get("coram") or snap.get("bench"))
            petitioner = _fmt_field(snap.get("petitioner") or snap.get("petitioner_name") or snap.get("pet_name"))
            pet_adv = _fmt_field(snap.get("petitioner_advocate") or snap.get("pet_advocate") or snap.get("pet_adv"))
            respondent = _fmt_field(snap.get("respondent") or snap.get("respondent_name") or snap.get("res_name"))
            res_adv = _fmt_field(snap.get("respondent_advocate") or snap.get("res_advocate") or snap.get("res_adv"))
            filing_dt = _fmt_field(snap.get("filing_date") or snap.get("date_of_filing"))
            reg_dt = _fmt_field(snap.get("registration_date") or snap.get("reg_date"))
            next_dt = _fmt_field(snap.get("next_hearing_date") or snap.get("next_date"))
            decision_dt = _fmt_field(snap.get("decision_date") or snap.get("disposal_date") or snap.get("date_of_decision"))
            case_status = _fmt_field(snap.get("case_status") or snap.get("status") or it.get("case_status") or snap.get("stage_of_case"))
            disposal_nature = _fmt_field(snap.get("nature_of_disposal") or snap.get("disposal_nature") or snap.get("case_stage"))
            acts = _fmt_field(snap.get("under_acts") or snap.get("acts") or snap.get("act"))
            sections = _fmt_field(snap.get("under_sections") or snap.get("sections") or snap.get("section"))
            sim_score = it.get("similarity_score") or snap.get("similarity_score") or snap.get("score")
            try:
                sim_str = f"{round(float(sim_score), 1)}%" if sim_score is not None else "N/A"
            except Exception:
                sim_str = _fmt_field(sim_score)

            card_hdr = Table(
                [[
                    Paragraph(f"Case #{idx}: {_xml_esc(party_title[:130])}", s_dossier_hdr),
                    Paragraph(f"<b>{v_label}</b>", ParagraphStyle("VH", parent=s_cell_bold, alignment=2, textColor=colors.white)),
                ]],
                colWidths=[134 * mm, 50 * mm],
            )
            card_hdr.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(v_hdr_bg)),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]))

            detail_rows = [
                [Paragraph("<b>CNR Number</b>", s_cell_sub), Paragraph(_xml_esc(cnr_val), s_cell_bold),
                 Paragraph("<b>Case No / Type / Year</b>", s_cell_sub), Paragraph(_xml_esc(f"{case_no} | {case_type} ({case_year})"), s_cell)],
                [Paragraph("<b>Court Name</b>", s_cell_sub), Paragraph(_xml_esc(court_name), s_cell),
                 Paragraph("<b>State / District</b>", s_cell_sub), Paragraph(_xml_esc(f"{state_dist} ({court_level})"), s_cell)],
                [Paragraph("<b>Petitioner(s)</b>", s_cell_sub), Paragraph(_xml_esc(petitioner), s_cell),
                 Paragraph("<b>Petitioner Advocate</b>", s_cell_sub), Paragraph(_xml_esc(pet_adv), s_cell)],
                [Paragraph("<b>Respondent(s)</b>", s_cell_sub), Paragraph(_xml_esc(respondent), s_cell),
                 Paragraph("<b>Respondent Advocate</b>", s_cell_sub), Paragraph(_xml_esc(res_adv), s_cell)],
                [Paragraph("<b>Filing / Reg. Date</b>", s_cell_sub), Paragraph(_xml_esc(f"Filed: {filing_dt} | Reg: {reg_dt}"), s_cell),
                 Paragraph("<b>Next / Decision Date</b>", s_cell_sub), Paragraph(_xml_esc(f"Next: {next_dt} | Decided: {decision_dt}"), s_cell)],
                [Paragraph("<b>Case Status / Stage</b>", s_cell_sub), Paragraph(_xml_esc(f"{case_status} ({disposal_nature})"), s_cell),
                 Paragraph("<b>Judge / Bench</b>", s_cell_sub), Paragraph(_xml_esc(judge_name), s_cell)],
                [Paragraph("<b>Acts &amp; Sections</b>", s_cell_sub), Paragraph(_xml_esc(f"Acts: {acts} | Sections: {sections}"), s_cell),
                 Paragraph("<b>Match Similarity</b>", s_cell_sub), Paragraph(_xml_esc(sim_str), s_cell)],
            ]
            t_style = [
                ("BACKGROUND", (0, 0), (0, -1), bg_soft),
                ("BACKGROUND", (2, 0), (2, -1), bg_soft),
                ("BOX", (0, 0), (-1, -1), 0.6, border_col),
                ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#e2e8f0")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("PADDING", (0, 0), (-1, -1), 3.8),
            ]
            if is_qc_verified:
                basis = _fmt_field((it.get("verification_basis") or "").replace("_", " ").title(), "Manual eCourts / Advocate Review")
                remarks = _fmt_field(it.get("advocate_remarks"), "Verified by Legal QC Advocate")
                verified_by = _fmt_field(it.get("verified_by"), "Legal QC Advocate")
                detail_rows.append([
                    Paragraph("<b>Legal QC Verdict</b>", s_cell_sub),
                    Paragraph(f"<font color='{v_hex}'><b>{v_label}</b></font> — {_xml_esc(basis)}", s_cell),
                    Paragraph("<b>Advocate Remarks</b>", s_cell_sub),
                    Paragraph(_xml_esc(f"{remarks} (By: {verified_by})"), s_cell),
                ])
                t_style.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor(v_bg)))

            detail_tbl = Table(detail_rows, colWidths=[31 * mm, 61 * mm, 31 * mm, 61 * mm])
            detail_tbl.setStyle(TableStyle(t_style))
            block = [sec6_heading_para, card_hdr, detail_tbl, Spacer(1, 3 * mm)] if idx == 1 else [card_hdr, detail_tbl, Spacer(1, 3 * mm)]
            story.append(KeepTogether(block))

    # ── 7. MCA Disqualified Directors & Corporate Compliance ──
    story.append(Paragraph(f"MCA DISQUALIFIED DIRECTORS &amp; CORPORATE COMPLIANCE ({len(final_mca)} Match{'es' if len(final_mca) != 1 else ''})", s_h2))
    if not final_mca:
        clear_mca = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No MCA Disqualified Director or Corporate Defaulter records matched for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_mca.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_mca)
    else:
        mca_rows = [[Paragraph("#", s_th), Paragraph("Company / Director Name", s_th), Paragraph("CIN / DIN", s_th), Paragraph("Category / Status", s_th), Paragraph("State", s_th)]]
        for i_m, m in enumerate(final_mca[:15], start=1):
            mca_rows.append([
                Paragraph(str(i_m), s_cell),
                Paragraph(_xml_esc(_fmt_field(m.get("name") or m.get("company_name"))), s_cell_bold),
                Paragraph(_xml_esc(_fmt_field(m.get("cin") or m.get("din"))), s_cell),
                Paragraph(_xml_esc(_fmt_field(m.get("status") or m.get("category"), "MCA Registry")), s_cell),
                Paragraph(_xml_esc(_fmt_field(m.get("state"), "India")), s_cell_sub),
            ])
        mca_tbl = Table(mca_rows, colWidths=[10 * mm, 64 * mm, 44 * mm, 42 * mm, 24 * mm], repeatRows=1)
        mca_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), amber_col),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
            ("GRID", (0, 0), (-1, -1), 0.35, border_col),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(mca_tbl)

    # ── 8. Global Sanctions, AML / PEP & Regulatory Watchlists (exact dashboard.html columns) ──
    story.append(Paragraph(f"GLOBAL SANCTIONS, AML / PEP &amp; REGULATORY WATCHLISTS ({len(final_aml)} Match{'es' if len(final_aml) != 1 else ''})", s_h2))
    if not final_aml:
        clear_aml = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No Global Sanctions, AML, or PEP watchlist matches found for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_aml.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_aml)
    else:
        aml_rows = [[
            Paragraph("#", s_th),
            Paragraph("Entity ID", s_th),
            Paragraph("Matched Name", s_th),
            Paragraph("Categories", s_th),
            Paragraph("Source Datasets", s_th),
            Paragraph("Identifiers / DOB", s_th),
            Paragraph("Score", s_th),
        ]]
        for i_a, m in enumerate(final_aml[:15], start=1):
            eid = _fmt_field(m.get("entity_id") or m.get("id"))
            m_name = _fmt_field(m.get("name") or m.get("caption"))
            cats_list = m.get("categories") or ([m.get("category")] if m.get("category") else ["Watchlist"])
            cats_txt = ", ".join(str(c).upper() for c in cats_list if c)
            ds_txt = _fmt_field(m.get("dataset_labels") or m.get("datasets") or m.get("dataset"), "OpenSanctions")
            dob_parts = []
            if m.get("identifiers"):
                dob_parts.append(_fmt_field(m.get("identifiers"), ""))
            raw_dob = m.get("birth_date") or m.get("dob") or m.get("birth_dates")
            if raw_dob:
                dob_clean = _fmt_field(raw_dob, "")
                if dob_clean:
                    dob_parts.append(f"DOB: {dob_clean}")
            id_dob = " | ".join(p for p in dob_parts if p) or _fmt_field(m.get("country"), "Global")
            sc_raw = m.get("match_score") if m.get("match_score") is not None else (m.get("similarity") if m.get("similarity") is not None else m.get("score"))
            try:
                sc_f = float(sc_raw)
                sc_txt = f"{round(sc_f * 100 if sc_f <= 1.0 else sc_f)}% Match"
            except Exception:
                sc_txt = _fmt_field(sc_raw, "Matched")
            aml_rows.append([
                Paragraph(str(i_a), s_cell),
                Paragraph(_xml_esc(eid[:20]), s_cell_sub),
                Paragraph(_xml_esc(m_name[:60]), s_cell_bold),
                Paragraph(f"<font color='#dc2626'><b>{_xml_esc(cats_txt[:40])}</b></font>", s_cell_sub),
                Paragraph(_xml_esc(ds_txt[:160]), s_cell_sub),
                Paragraph(_xml_esc(id_dob[:60]), s_cell_sub),
                Paragraph(f"<font color='#d97706'><b>{_xml_esc(sc_txt)}</b></font>", s_cell_bold),
            ])
        aml_tbl = Table(aml_rows, colWidths=[8 * mm, 22 * mm, 32 * mm, 24 * mm, 48 * mm, 30 * mm, 20 * mm], repeatRows=1)
        aml_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), cyan),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
            ("GRID", (0, 0), (-1, -1), 0.35, border_col),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 3.8),
        ]))
        story.append(aml_tbl)

    # ── 9. RBI Credit & Wilful Defaulters Registry ──
    story.append(Paragraph(f"RBI CREDIT &amp; WILFUL DEFAULTERS REGISTRY ({len(final_defs)} Match{'es' if len(final_defs) != 1 else ''})", s_h2))
    if not final_defs:
        clear_def = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No RBI Credit or Suit-Filed Wilful Defaulter records matched for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_def.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_def)
    else:
        def_rows = [[Paragraph("#", s_th), Paragraph("Borrower / Party Name", s_th), Paragraph("Bank / Institution", s_th), Paragraph("Amount / Status", s_th)]]
        for i_d, d_row in enumerate(final_defs[:15], start=1):
            def_rows.append([
                Paragraph(str(i_d), s_cell),
                Paragraph(_xml_esc(_fmt_field(d_row.get("borrower_name") or d_row.get("name"))), s_cell_bold),
                Paragraph(_xml_esc(_fmt_field(d_row.get("bank_name"), "RBI Registry")), s_cell),
                Paragraph(_xml_esc(_fmt_field(d_row.get("amount") or d_row.get("status"), "Recorded")), s_cell_sub),
            ])
        def_tbl = Table(def_rows, colWidths=[10 * mm, 76 * mm, 56 * mm, 42 * mm], repeatRows=1)
        def_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), red_col),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
            ("GRID", (0, 0), (-1, -1), 0.35, border_col),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(def_tbl)

    # ── 10. Tribunal Cases Registry (NGT & Statutory Tribunals) ──
    story.append(Paragraph(f"TRIBUNAL CASES REGISTRY — NGT &amp; STATUTORY TRIBUNALS ({len(final_tribs)} Match{'es' if len(final_tribs) != 1 else ''})", s_h2))
    if not final_tribs:
        clear_trib = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No National Green Tribunal (NGT) or Statutory Tribunal records matched for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_trib.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_trib)
    else:
        tr_rows = [[Paragraph("#", s_th), Paragraph("Party / Case Title", s_th), Paragraph("Tribunal", s_th), Paragraph("Case Number / Status", s_th)]]
        for i_t, t_row in enumerate(final_tribs[:15], start=1):
            tr_rows.append([
                Paragraph(str(i_t), s_cell),
                Paragraph(_xml_esc(_fmt_field(t_row.get("party_name") or t_row.get("case_title"))), s_cell_bold),
                Paragraph(_xml_esc(_fmt_field(t_row.get("tribunal_name"), "NGT / Tribunal")), s_cell),
                Paragraph(_xml_esc(_fmt_field(t_row.get("case_number") or t_row.get("status"), "Recorded")), s_cell_sub),
            ])
        tr_tbl = Table(tr_rows, colWidths=[10 * mm, 76 * mm, 52 * mm, 46 * mm], repeatRows=1)
        tr_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), emerald),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
            ("GRID", (0, 0), (-1, -1), 0.35, border_col),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(tr_tbl)

    # ── 11. Conclusion & Risk Indicator Guide ──
    story.append(Paragraph("CONCLUSION &amp; RISK INDICATOR GUIDE", s_h2))
    concl_txt = (
        f"<b>Due-Diligence Conclusion:</b> Based on {'Advocate-verified' if is_qc_verified else 'automated'} Indian court records and Quad-Source screening "
        f"for <b>{_xml_esc(subject_display)}</b>, the composite risk profile is rated "
        f"<font color='{risk_hex}'><b>{risk_label} ({risk_score}/100)</b></font>. "
        f"{'Confirmed criminal or adverse regulatory/defaulter indicators require immediate legal review prior to onboarding.' if risk_score >= 61 else ('Civil/commercial litigation or inconclusive items warrant standard compliance review.' if risk_score >= 26 else 'No adverse judicial, sanctions, MCA disqualification, or defaulter hits were identified.')}"
    )
    concl_box = Table([[Paragraph(concl_txt, s_cell)]], colWidths=[184 * mm])
    concl_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(risk_bg)),
        ("BOX", (0, 0), (-1, -1), 0.6, border_col),
        ("LINEBEFORE", (0, 0), (0, -1), 3.0, colors.HexColor(risk_hex)),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(concl_box)
    story.append(Spacer(1, 2.5 * mm))

    guide_tbl = Table(
        [
            [
                Paragraph("<b>Risk Indicator</b>", s_cell_bold),
                Paragraph("<font color='#059669'><b>No Risk (0 – 25)</b></font>", ParagraphStyle("G1", parent=s_cell_bold, alignment=1)),
                Paragraph("<font color='#d97706'><b>Moderate Risk (26 – 60)</b></font>", ParagraphStyle("G2", parent=s_cell_bold, alignment=1)),
                Paragraph("<font color='#dc2626'><b>High Risk (61 – 100)</b></font>", ParagraphStyle("G3", parent=s_cell_bold, alignment=1)),
            ],
            [
                Paragraph("<b>Guide to Interpretation</b>", s_cell_bold),
                Paragraph("No adverse risk found across Indian Courts, Global AML/PEP, MCA Corporate, and RBI Defaulters.", s_cell_sub),
                Paragraph("Moderate risk (civil/commercial disputes, dormant company links, or PEP status without criminal/sanction hits).", s_cell_sub),
                Paragraph("High risk due to criminal proceedings, regulatory debarments, global sanctions, or MCA disqualifications.", s_cell_sub),
            ],
        ],
        colWidths=[34 * mm, 50 * mm, 50 * mm, 50 * mm],
    )
    guide_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), meta_bg),
        ("BACKGROUND", (1, 0), (1, 0), colors.HexColor("#ecfdf5")),
        ("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#fffbeb")),
        ("BACKGROUND", (3, 0), (3, 0), colors.HexColor("#fef2f2")),
        ("GRID", (0, 0), (-1, -1), 0.5, border_col),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("PADDING", (0, 0), (-1, -1), 4.5),
    ]))
    story.append(guide_tbl)

    # ── 12. Comprehensive Court, AML/PEP & MCA Search Coverage Matrix (exact grouped dashboard.html matrix) ──
    story.append(Paragraph("COMPREHENSIVE COURT, AML/PEP &amp; MCA SEARCH COVERAGE MATRIX", s_h2))

    def _cov_status(cnt: int, clear_txt: str = "No Case Found") -> Paragraph:
        if cnt > 0:
            return Paragraph(f"<font color='#dc2626'><b>{cnt} Match{'es' if cnt != 1 else ''} Found</b></font>", s_cell_bold)
        return Paragraph(f"<font color='#059669'><b>{clear_txt}</b></font>", s_cell_bold)

    s_cat_row = ParagraphStyle("CatRow", parent=s_cell_bold, fontSize=7.0, textColor=navy_dark)
    sanc_cnt = int(os_category_counts.get("sanctions", 0))
    pep_cnt = int(os_category_counts.get("peps", 0))
    debar_cnt = int(os_category_counts.get("debarment", 0))
    crime_cnt = int(os_category_counts.get("crime", 0))

    cov_rows = [
        [Paragraph("#", s_th), Paragraph("Courts / Databases", s_th), Paragraph("Coverage", s_th), Paragraph("Source", s_th), Paragraph("Status", s_th)],
        [Paragraph("<b>INDIAN COURTS</b>", s_cat_row), "", "", "", ""],
        [Paragraph("1", s_cell), Paragraph("<b>Supreme Court</b>", s_cell_bold), Paragraph("Apex constitutional, civil &amp; criminal appellate docket (1947 Onwards)", s_cell_sub), Paragraph("INDIAN COURTS", s_cell_sub), _cov_status(court_buckets["Supreme Court"])],
        [Paragraph("2", s_cell), Paragraph("<b>High Courts</b>", s_cell_bold), Paragraph("Appellate, commercial &amp; writ jurisdictions across 25 High Courts", s_cell_sub), Paragraph("INDIAN COURTS", s_cell_sub), _cov_status(court_buckets["High Court"])],
        [Paragraph("3", s_cell), Paragraph("<b>District / Civil / Criminal Courts</b>", s_cell_bold), Paragraph("District, Sessions, Magistrate &amp; Civil Courts", s_cell_sub), Paragraph("INDIAN COURTS", s_cell_sub), _cov_status(court_buckets["District Court"])],
        [Paragraph("4", s_cell), Paragraph("<b>Pendency of Court Cases Search</b>", s_cell_bold), Paragraph("Active pending litigation across national judicial grids", s_cell_sub), Paragraph("INDIAN COURTS", s_cell_sub), _cov_status(pending_all)],
        [Paragraph("<b>GLOBAL SANCTIONS, AML / PEP &amp; DEBARMENTS</b>", s_cat_row), "", "", "", ""],
        [Paragraph("5", s_cell), Paragraph("<b>Global Sanctions &amp; AML / CFT</b>", s_cell_bold), Paragraph("OFAC, UN, EU, UK, FCA &amp; Regulatory Watchlists", s_cell_sub), Paragraph("GLOBAL AML / PEP", s_cell_sub), _cov_status(sanc_cnt)],
        [Paragraph("6", s_cell), Paragraph("<b>Politically Exposed Persons (PEPs)</b>", s_cell_bold), Paragraph("Global &amp; Indian Parliament / State PEPs", s_cell_sub), Paragraph("GLOBAL AML / PEP", s_cell_sub), _cov_status(pep_cnt)],
        [Paragraph("7", s_cell), Paragraph("<b>Debarred Companies &amp; Individuals</b>", s_cell_bold), Paragraph("NSE Debarred, World Bank, ADB &amp; global debarments", s_cell_sub), Paragraph("GLOBAL AML / PEP", s_cell_sub), _cov_status(debar_cnt)],
        [Paragraph("8", s_cell), Paragraph("<b>Warrants &amp; Criminal Entities</b>", s_cell_bold), Paragraph("Interpol Red Notices &amp; global wanted registries", s_cell_sub), Paragraph("GLOBAL AML / PEP", s_cell_sub), _cov_status(crime_cnt)],
        [Paragraph("<b>MCA CORPORATE &amp; DIRECTOR COMPLIANCE</b>", s_cat_row), "", "", "", ""],
        [Paragraph("9", s_cell), Paragraph("<b>MCA Disqualified Directors &amp; Defaulters</b>", s_cell_bold), Paragraph("Disqualified Directors u/s 164(2)(a), Defaulter Cos./Directors", s_cell_sub), Paragraph("MCA REGISTRY", s_cell_sub), _cov_status(mca_count)],
        [Paragraph("10", s_cell), Paragraph("<b>India KYB (Strike-Off, Dormant, Vanishing)</b>", s_cell_bold), Paragraph("Struck-off Companies/LLPs, Dormant, Vanishing &amp; MLM registries", s_cell_sub), Paragraph("MCA REGISTRY", s_cell_sub), _cov_status(0)],
        [Paragraph("<b>RBI DEFAULTERS, TRIBUNALS &amp; VERIFICATION</b>", s_cat_row), "", "", "", ""],
        [Paragraph("11", s_cell), Paragraph("<b>RBI Credit &amp; Wilful Defaulters</b>", s_cell_bold), Paragraph("Suit-Filed Rs. 25L+ &amp; All-Banks Wilful Defaulter Lists", s_cell_sub), Paragraph("RBI / BANKS", s_cell_sub), _cov_status(defaulter_count)],
        [Paragraph("12", s_cell), Paragraph("<b>Tribunals (NGT &amp; Statutory)</b>", s_cell_bold), Paragraph("National Green Tribunal &amp; statutory adjudications", s_cell_sub), Paragraph("TRIBUNAL DB", s_cell_sub), _cov_status(tribunal_count)],
    ]
    cat_row_indices = [1, 6, 11, 14]
    if is_qc_verified:
        cov_rows.append([
            Paragraph("13", s_cell), Paragraph("<b>Legal Advocate Manual QC</b>", s_cell_bold),
            Paragraph("Human Advocate cross-verification against identity clues", s_cell_sub),
            Paragraph("WATCH DOG QC", s_cell_sub), Paragraph("<font color='#1e40af'><b>Verified</b></font>", s_cell_bold),
        ])
    cov_tbl = Table(cov_rows, colWidths=[10 * mm, 46 * mm, 76 * mm, 26 * mm, 26 * mm], repeatRows=1)
    cov_style = [
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("GRID", (0, 0), (-1, -1), 0.35, border_col),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 3.6),
    ]
    for ci in cat_row_indices:
        cov_style.append(("SPAN", (0, ci), (-1, ci)))
        cov_style.append(("BACKGROUND", (0, ci), (-1, ci), meta_bg))
    cov_tbl.setStyle(TableStyle(cov_style))
    story.append(cov_tbl)

    # ── 13. Digital Signature & Self-Attestation Block (if configured) ──
    if b_info.get("enable_signature") and (b_info.get("signature_path") or b_info.get("signatory_name")):
        story.append(Spacer(1, 3 * mm))
        story.append(HRFlowable(width="100%", thickness=0.5, color=border_col))
        story.append(Spacer(1, 2.5 * mm))
        story.append(Paragraph("<b>DIGITALLY SIGNED &amp; ATTESTED</b>", ParagraphStyle("SigH", parent=s_cell_bold, textColor=navy, spaceAfter=3)))
        if b_info.get("attestation_text"):
            story.append(Paragraph(_xml_esc(b_info.get("attestation_text")), s_cell))
            story.append(Spacer(1, 2 * mm))
        sig_path = b_info.get("signature_path")
        if sig_path and os.path.isfile(str(sig_path)):
            try:
                story.append(RLImage(sig_path, width=42 * mm, height=15 * mm, kind="proportional"))
                story.append(Spacer(1, 2 * mm))
            except Exception:
                pass
        sig_name = _xml_esc(b_info.get("signatory_name") or "Authorized Signatory")
        sig_title = _xml_esc(b_info.get("signatory_title") or "")
        story.append(Paragraph(f"<b>{sig_name}</b>" + (f" &nbsp;|&nbsp; {sig_title}" if sig_title else ""), s_cell))

    # ── 14. Legal Disclaimer & Watch Dog AI Verified Signatory Card ──
    story.append(Spacer(1, 4 * mm))
    custom_footer = (b_info.get("footer_text") or "").strip() if is_wl else ""
    disc_left = Paragraph(
        f"<b>Disclaimer:</b> This AES-256 protected report (ID: {_xml_esc(req_code)}) is generated from public judicial records "
        f"(Supreme Court, High Courts, District/Magistrate Courts), Global Sanctions &amp; AML/PEP watchlists, MCA compliance registries, "
        f"and RBI Defaulters/Tribunal registries"
        f"{', and cross-verified by the Watch Dog AI Legal Advocate QC Team' if is_qc_verified else ''}. "
        f"Searches exclude Juvenile Justice Courts as records are not public. "
        f"{_xml_esc(custom_footer) if custom_footer else 'Strictly confidential.'}",
        s_footer,
    )
    disc_right = Paragraph(
        f"<font color='#1e40af'><b>[ {(_xml_esc(brand_title) + ' VERIFIED').upper()} ]</b></font><br/>"
        f"<b>Verification &amp; Compliance Desk</b><br/>"
        f"<font size='6.5' color='#64748b'>{_xml_esc(brand_title)} — Legal, AML &amp; MCA Intelligence</font>",
        ParagraphStyle("DR", parent=s_cell, alignment=2, leading=10),
    )
    disc_tbl = Table([[disc_left, disc_right]], colWidths=[126 * mm, 58 * mm])
    disc_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), bg_soft),
        ("BOX", (0, 0), (-1, -1), 0.7, border_col),
        ("LINEBEFORE", (1, 0), (1, 0), 0.6, border_col),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(disc_tbl)

    doc.build(story)
    return buf.getvalue()

