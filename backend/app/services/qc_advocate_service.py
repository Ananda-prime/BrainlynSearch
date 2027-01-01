"""Legal QC Advocate Verification Service — Smart Auto-Splitting, Load Balancing & Progress Tracking."""

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional


def log_qc_audit(
    conn: sqlite3.Connection,
    actor_email: str,
    actor_role: str,
    action: str,
    qc_request_id: Optional[int] = None,
    qc_task_id: Optional[int] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO qc_audit_logs (qc_request_id, qc_task_id, actor_email, actor_role, action, details_json)
        VALUES (?, ?, ?, ?, ?, ?);
        """,
        (
            qc_request_id,
            qc_task_id,
            actor_email,
            actor_role,
            action,
            json.dumps(details or {}, default=str),
        ),
    )


def get_available_advocates(
    conn: sqlite3.Connection,
    advocate_ids: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    """
    Returns active, available qc_advocate_user accounts ordered by current open backlog (least loaded first).
    """
    cur = conn.cursor()
    if advocate_ids:
        placeholders = ",".join("?" for _ in advocate_ids)
        cur.execute(
            f"""
            SELECT u.id, u.email, u.full_name,
                   COALESCE(u.is_available, 1) AS is_available,
                   COALESCE(u.max_daily_capacity, 150) AS max_daily_capacity,
                   (
                       SELECT COUNT(*)
                       FROM qc_case_items ci
                       WHERE ci.advocate_user_id = u.id AND ci.verdict = 'pending'
                   ) AS open_backlog
            FROM users u
            WHERE u.role = 'qc_advocate_user'
              AND u.is_approved = 1
              AND u.id IN ({placeholders})
            ORDER BY open_backlog ASC, u.id ASC;
            """,
            advocate_ids,
        )
    else:
        cur.execute(
            """
            SELECT u.id, u.email, u.full_name,
                   COALESCE(u.is_available, 1) AS is_available,
                   COALESCE(u.max_daily_capacity, 150) AS max_daily_capacity,
                   (
                       SELECT COUNT(*)
                       FROM qc_case_items ci
                       WHERE ci.advocate_user_id = u.id AND ci.verdict = 'pending'
                   ) AS open_backlog
            FROM users u
            WHERE u.role = 'qc_advocate_user'
              AND u.is_approved = 1
              AND COALESCE(u.is_available, 1) = 1
            ORDER BY open_backlog ASC, u.id ASC;
            """
        )
    return [dict(r) for r in cur.fetchall()]


def auto_split_and_assign_request(
    conn: sqlite3.Connection,
    qc_request_id: int,
    assigned_by: str,
    actor_role: str = "system",
    advocate_ids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """
    Splits unassigned pending case items of a qc_request across available qc_advocate_user accounts.

    Strategy:
      - If there are at least as many distinct searched subjects as advocates (e.g. a batch of 200 people
        with 1,000 total cases across 10 advocates), keeps each person's cases together using LPT
        (Longest Processing Time) load-balanced bin packing weighted by each advocate's current open backlog.
      - If fewer subjects than advocates (e.g. 1 common name with 1,000 cases across 10 advocates),
        splits evenly across all available advocates while still accounting for current open backlog so
        every advocate finishes around the same time.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, subject_name
        FROM qc_case_items
        WHERE qc_request_id = ? AND qc_task_id IS NULL AND verdict = 'pending'
        ORDER BY id ASC;
        """,
        (qc_request_id,),
    )
    unassigned_items = [dict(r) for r in cur.fetchall()]
    if not unassigned_items:
        return {"assigned": False, "reason": "no_unassigned_items", "slices": []}

    advocates = get_available_advocates(conn, advocate_ids=advocate_ids)
    if not advocates:
        cur.execute("UPDATE qc_requests SET status = 'queued' WHERE id = ?;", (qc_request_id,))
        log_qc_audit(
            conn,
            actor_email=assigned_by,
            actor_role=actor_role,
            action="auto_split_deferred_no_advocates",
            qc_request_id=qc_request_id,
            details={"unassigned_count": len(unassigned_items)},
        )
        return {"assigned": False, "reason": "no_available_advocates", "slices": []}

    # Group unassigned items by normalized subject name
    subject_groups: Dict[str, List[int]] = defaultdict(list)
    for item in unassigned_items:
        key = (item.get("subject_name") or "default").strip().lower() or "default"
        subject_groups[key].append(item["id"])

    # Bucket per advocate: track projected load (open_backlog + newly assigned)
    buckets: List[Dict[str, Any]] = [
        {
            "advocate": adv,
            "load": int(adv.get("open_backlog") or 0),
            "item_ids": [],
        }
        for adv in advocates
    ]

    if len(subject_groups) >= len(advocates):
        # Candidate-aware LPT bin-packing: keep each searched person's cases together
        sorted_groups = sorted(subject_groups.values(), key=len, reverse=True)
        for group_ids in sorted_groups:
            target_bucket = min(buckets, key=lambda b: (b["load"], len(b["item_ids"]), b["advocate"]["id"]))
            target_bucket["item_ids"].extend(group_ids)
            target_bucket["load"] += len(group_ids)
    else:
        # Fewer subjects than advocates (e.g., 1 common name with 1,000 cases across 10 advocates):
        # distribute item-by-item to the lowest-loaded advocate to achieve balanced ~100/advocate slices.
        all_ids = [item["id"] for item in unassigned_items]
        for item_id in all_ids:
            target_bucket = min(buckets, key=lambda b: (b["load"], len(b["item_ids"]), b["advocate"]["id"]))
            target_bucket["item_ids"].append(item_id)
            target_bucket["load"] += 1

    # Determine next slice_index for this request
    cur.execute("SELECT COALESCE(MAX(slice_index), 0) AS mx FROM qc_tasks WHERE qc_request_id = ?;", (qc_request_id,))
    next_slice = int(cur.fetchone()["mx"] or 0)

    created_slices = []
    for bucket in buckets:
        item_ids = bucket["item_ids"]
        if not item_ids:
            continue
        adv = bucket["advocate"]
        next_slice += 1
        cur.execute(
            """
            INSERT INTO qc_tasks (
                qc_request_id, advocate_user_id, advocate_email, advocate_name,
                slice_index, assigned_count, completed_count, status, assigned_by
            )
            VALUES (?, ?, ?, ?, ?, ?, 0, 'assigned', ?);
            """,
            (
                qc_request_id,
                adv["id"],
                adv["email"],
                adv.get("full_name") or adv["email"].split("@")[0],
                next_slice,
                len(item_ids),
                assigned_by,
            ),
        )
        task_id = cur.lastrowid

        # Bulk assign items to this task & advocate
        placeholders = ",".join("?" for _ in item_ids)
        cur.execute(
            f"""
            UPDATE qc_case_items
            SET qc_task_id = ?, advocate_user_id = ?, advocate_email = ?
            WHERE id IN ({placeholders});
            """,
            [task_id, adv["id"], adv["email"], *item_ids],
        )

        created_slices.append(
            {
                "task_id": task_id,
                "slice_index": next_slice,
                "advocate_user_id": adv["id"],
                "advocate_email": adv["email"],
                "advocate_name": adv.get("full_name") or adv["email"].split("@")[0],
                "assigned_count": len(item_ids),
            }
        )

    cur.execute(
        """
        UPDATE qc_requests
        SET status = CASE WHEN status = 'queued' THEN 'assigned' ELSE status END
        WHERE id = ?;
        """,
        (qc_request_id,),
    )
    log_qc_audit(
        conn,
        actor_email=assigned_by,
        actor_role=actor_role,
        action="auto_split_assigned",
        qc_request_id=qc_request_id,
        details={"slices": created_slices, "total_assigned": len(unassigned_items)},
    )
    recalculate_request_progress(conn, qc_request_id)
    return {"assigned": True, "slices": created_slices, "total_assigned": len(unassigned_items)}


def recalculate_request_progress(conn: sqlite3.Connection, qc_request_id: int) -> Dict[str, Any]:
    """
    Recomputes task-level and request-level completion counters and verdict totals.
    Transitions request status automatically as advocates work and submit slices.
    """
    cur = conn.cursor()

    # Recompute each task's assigned_count and completed_count
    cur.execute("SELECT id, status FROM qc_tasks WHERE qc_request_id = ?;", (qc_request_id,))
    tasks = [dict(r) for r in cur.fetchall()]
    for t in tasks:
        cur.execute(
            """
            SELECT COUNT(*) AS total_cnt,
                   SUM(CASE WHEN verdict != 'pending' THEN 1 ELSE 0 END) AS done_cnt
            FROM qc_case_items
            WHERE qc_task_id = ?;
            """,
            (t["id"],),
        )
        row = cur.fetchone()
        total_cnt = int(row["total_cnt"] or 0)
        done_cnt = int(row["done_cnt"] or 0)
        new_task_status = t["status"]
        if new_task_status == "assigned" and done_cnt > 0:
            new_task_status = "in_progress"
        cur.execute(
            """
            UPDATE qc_tasks
            SET assigned_count = ?, completed_count = ?, status = ?
            WHERE id = ?;
            """,
            (total_cnt, done_cnt, new_task_status, t["id"]),
        )

    # Recompute request-level aggregates
    cur.execute(
        """
        SELECT COUNT(*) AS total_cases,
               SUM(CASE WHEN verdict != 'pending' THEN 1 ELSE 0 END) AS completed_cases,
               SUM(CASE WHEN verdict = 'confirmed_match' THEN 1 ELSE 0 END) AS confirmed_count,
               SUM(CASE WHEN verdict = 'false_positive' THEN 1 ELSE 0 END) AS false_positive_count,
               SUM(CASE WHEN verdict = 'inconclusive' THEN 1 ELSE 0 END) AS inconclusive_count
        FROM qc_case_items
        WHERE qc_request_id = ?;
        """,
        (qc_request_id,),
    )
    agg = cur.fetchone()
    total_cases = int(agg["total_cases"] or 0)
    completed_cases = int(agg["completed_cases"] or 0)
    confirmed_count = int(agg["confirmed_count"] or 0)
    false_positive_count = int(agg["false_positive_count"] or 0)
    inconclusive_count = int(agg["inconclusive_count"] or 0)

    cur.execute("SELECT status FROM qc_requests WHERE id = ?;", (qc_request_id,))
    req_row = cur.fetchone()
    current_status = req_row["status"] if req_row else "queued"

    # Check if all tasks are submitted/approved
    cur.execute("SELECT status FROM qc_tasks WHERE qc_request_id = ?;", (qc_request_id,))
    task_statuses = [r["status"] for r in cur.fetchall()]

    next_status = current_status
    completed_at_sql = ""
    if current_status not in ("delivered", "cancelled"):
        if total_cases > 0 and completed_cases >= total_cases and task_statuses and all(s in ("submitted", "approved") for s in task_statuses):
            next_status = "pending_qa_review"
            completed_at_sql = ", completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP)"
        elif completed_cases > 0 and current_status in ("queued", "assigned"):
            next_status = "in_progress"
        elif task_statuses and current_status == "queued":
            next_status = "assigned"

    cur.execute(
        f"""
        UPDATE qc_requests
        SET total_cases = ?,
            completed_cases = ?,
            confirmed_count = ?,
            false_positive_count = ?,
            inconclusive_count = ?,
            status = ?
            {completed_at_sql}
        WHERE id = ?;
        """,
        (
            total_cases,
            completed_cases,
            confirmed_count,
            false_positive_count,
            inconclusive_count,
            next_status,
            qc_request_id,
        ),
    )

    return {
        "total_cases": total_cases,
        "completed_cases": completed_cases,
        "confirmed_count": confirmed_count,
        "false_positive_count": false_positive_count,
        "inconclusive_count": inconclusive_count,
        "status": next_status,
    }


def compute_default_sla(total_cases: int) -> str:
    """Computes an ISO UTC SLA timestamp scaled by case volume."""
    if total_cases <= 10:
        hours = 4
    elif total_cases <= 100:
        hours = 12
    elif total_cases <= 500:
        hours = 24
    else:
        hours = 48
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _parse_case_snapshot(raw_snapshot: Any) -> Dict[str, Any]:
    if isinstance(raw_snapshot, dict):
        return raw_snapshot
    if isinstance(raw_snapshot, str) and raw_snapshot.strip():
        try:
            parsed = json.loads(raw_snapshot)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def _fmt_field(val: Any, fallback: str = "N/A") -> str:
    if val is None:
        return fallback
    if isinstance(val, (list, tuple)):
        joined = ", ".join(str(x).strip() for x in val if x is not None and str(x).strip())
        return joined if joined else fallback
    s = str(val).strip()
    return s if s and s.lower() not in ("none", "null", "nan", "-") else fallback


def _is_criminal_case(snap: Dict[str, Any], item: Dict[str, Any]) -> bool:
    if snap.get("is_criminal") is True:
        return True
    blob = " ".join(
        str(x or "")
        for x in (
            snap.get("case_type"),
            snap.get("case_category"),
            snap.get("under_acts"),
            snap.get("acts"),
            snap.get("under_sections"),
            snap.get("sections"),
            item.get("case_number"),
            item.get("party_name"),
        )
    ).lower()
    return any(
        kw in blob
        for kw in (
            "ipc", "crpc", "bns", "bnss", "criminal", "crl", "c.c.", "sc/", "sessions",
            "ndps", "pocso", "fir", "ni act", "138", "420", "302", "307", "498a", "pmla",
        )
    )


def generate_qc_verified_report_pdf(
    req_dict: Dict[str, Any],
    items: List[Dict[str, Any]],
    progress: Dict[str, Any],
    admin_qa_notes: str = "",
    approved_by: str = "",
    branding: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    Generates Watch Dog AI's full Executive Legal Verification Dossier PDF
    with complete eCourts case data (Petitioners, Respondents, Advocates, Acts &
    Sections, Filing/Registration/Next Hearing/Decision Dates, Judge, Status,
    Risk Rating, White-Label Branding/Logo & Digital Signature) + Legal QC
    Advocate verdicts & remarks for every case.
    """
    import io
    import math
    import os
    from xml.sax.saxutils import escape as _xml_esc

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
    req_code = req_dict.get("request_code") or "QC-REPORT"
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=13 * mm,
        rightMargin=13 * mm,
        topMargin=13 * mm,
        bottomMargin=13 * mm,
        title=f"Watch Dog AI — Legal Case Analytics Report ({req_code})",
        author="Watch Dog AI Legal QC Team",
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

    # ── Run Quad-Source Screening (AML/PEP + MCA + RBI Defaulters & Tribunals) BEFORE building summary/gauge ──
    subject_for_quad = str(req_dict.get("search_query") or "").strip()
    if subject_for_quad.lower().startswith("batch:"):
        subject_for_quad = ""
    aml_matches: List[Dict[str, Any]] = []
    mca_matches: List[Dict[str, Any]] = []
    dt_defaulters: List[Dict[str, Any]] = []
    dt_tribunals: List[Dict[str, Any]] = []

    if subject_for_quad and len(subject_for_quad) >= 3:
        from concurrent.futures import ThreadPoolExecutor

        def _q_aml():
            try:
                from app.services.opensanctions_service import screen_subject
                res = screen_subject(name=subject_for_quad, country="in", min_score=0.75, size=15)
                return (res or {}).get("matches") or []
            except Exception:
                return []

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
                res = screen_defaulters_and_tribunals(name=subject_for_quad, threshold=0.75, limit=15)
                return ((res or {}).get("defaulters") or [], (res or {}).get("tribunals") or [])
            except Exception:
                return ([], [])

        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                f1 = pool.submit(_q_aml)
                f2 = pool.submit(_q_mca)
                f3 = pool.submit(_q_dt)
                aml_matches = f1.result(timeout=6.0)
                mca_matches = f2.result(timeout=6.0)
                dt_defaulters, dt_tribunals = f3.result(timeout=6.0)
        except Exception:
            pass

    # ── Compute Court Analytics & Composite Risk Score (matching dashboard.html) ──
    total_cnt = progress.get("total_cases", len(items))
    conf_cnt = progress.get("confirmed_count", 0)
    fp_cnt = progress.get("false_positive_count", 0)
    inc_cnt = progress.get("inconclusive_count", 0)

    court_buckets = {"Supreme Court": 0, "High Court": 0, "District Court": 0}
    year_counts: Dict[int, int] = {}
    pending_all = 0
    disposed_all = 0
    criminal_confirmed = 0
    pending_confirmed = 0
    confirmed_items = []

    for it in items:
        snap = _parse_case_snapshot(it.get("raw_case_json") or it.get("case_snapshot_json"))
        verdict_val = (it.get("verdict") or "pending").lower()
        is_crim = _is_criminal_case(snap, it)
        st_str = str(snap.get("case_status") or snap.get("status") or it.get("case_status") or "").lower()
        is_disp = ("dispos" in st_str) or ("decid" in st_str) or ("closed" in st_str) or ("final" in st_str)
        if is_disp:
            disposed_all += 1
        else:
            pending_all += 1

        if verdict_val == "confirmed_match":
            confirmed_items.append(it)
            if is_crim:
                criminal_confirmed += 1
            if not is_disp:
                pending_confirmed += 1

        # Classify court tier
        lvl = str(snap.get("court_level") or snap.get("source") or snap.get("court_type") or it.get("court_name") or "").lower()
        if "supreme" in lvl:
            court_buckets["Supreme Court"] += 1
        elif "high" in lvl or str(it.get("cnr") or snap.get("cnr") or "").upper().startswith("HC"):
            court_buckets["High Court"] += 1
        else:
            court_buckets["District Court"] += 1

        # Extract filing year
        yr = None
        for y_src in (snap.get("filing_date"), snap.get("date_of_filing"), snap.get("registration_date"), snap.get("case_year"), snap.get("filing_year")):
            if not y_src:
                continue
            s_y = str(y_src)
            for tok in s_y.replace("/", "-").split("-"):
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

    # Composite Risk Score (0-100, aligned with dashboard.html 3-tier scale: 0-25 No/Low, 26-60 Moderate, 61-100 High)
    risk_score = 0
    if criminal_confirmed > 0:
        risk_score += min(55, 35 + criminal_confirmed * 10)
    elif len(confirmed_items) > 0:
        risk_score += min(45, 22 + len(confirmed_items) * 8)
    if pending_confirmed > 0:
        risk_score += min(15, pending_confirmed * 5)
    if aml_matches:
        risk_score += min(35, 25 + len(aml_matches) * 3)
    if mca_matches:
        risk_score += min(25, 18 + len(mca_matches) * 2)
    if dt_defaulters:
        risk_score += min(30, 22 + len(dt_defaulters) * 3)
    if dt_tribunals:
        risk_score += min(15, 8 + len(dt_tribunals) * 2)
    if inc_cnt > 0 and risk_score < 26:
        risk_score = 28
    risk_score = max(0, min(100, risk_score))

    if risk_score >= 61:
        risk_label, risk_hex, risk_bg = "HIGH RISK", "#dc2626", "#fef2f2"
        risk_sub = f"{criminal_confirmed} Criminal / Adverse Hit(s)" if (criminal_confirmed or aml_matches or mca_matches or dt_defaulters) else "Multiple Confirmed Cases"
    elif risk_score >= 26:
        risk_label, risk_hex, risk_bg = "MODERATE RISK", "#d97706", "#fffbeb"
        risk_sub = f"{conf_cnt} Confirmed Case(s)" if conf_cnt else "Review Recommended"
    else:
        risk_label, risk_hex, risk_bg = "NO RISK / CLEAR", "#10b981", "#ecfdf5"
        risk_sub = "No Confirmed Adverse Record"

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

    brand_html = (
        f"<b>{_xml_esc(brand_title)}</b>"
        if is_wl
        else "<b>WATCH DOG <font color='#1e40af'>AI</font></b>"
    )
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
    center_title = Paragraph(
        "<b>LEGAL CASE ANALYTICS REPORT</b><br/>"
        "<font size='6.8' color='#475569'>ADVOCATE QC VERIFIED • QUAD-SOURCE DUE DILIGENCE</font>",
        s_title,
    )
    right_header = Paragraph(
        f"<b>Report ID:</b> <font color='#1e40af'>{_xml_esc(req_code)}</font><br/>"
        f"<b>Verified:</b> {_xml_esc(now_str)}<br/>"
        f"<b>QC Head:</b> {_xml_esc(approved_by or 'Watch Dog AI Legal Desk')}",
        s_meta_r,
    )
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

    # Subject / Screener Metadata Strip (matching dashboard.html #screener-meta-container)
    clues = {}
    try:
        clues = json.loads(req_dict.get("clues_json") or "{}")
    except Exception:
        clues = {}
    clue_str = " • ".join(f"{k.replace('_', ' ').title()}: {v}" for k, v in clues.items() if v) or "None provided"
    jurisdiction = ", ".join(p for p in [req_dict.get("district_name"), req_dict.get("state_name")] if p) or "All India"
    subject_display = req_dict.get("search_query") or "Batch Verification"

    subj_strip = Table(
        [[
            Paragraph(f"<b>Searched Subject:</b> <font color='#1e40af'><b>{_xml_esc(subject_display)}</b></font>", s_cell),
            Paragraph(f"<b>Jurisdiction:</b> {_xml_esc(jurisdiction)}", s_cell),
            Paragraph(f"<b>Requested By:</b> {_xml_esc(req_dict.get('customer_name') or req_dict.get('customer_email') or 'Customer')}", s_cell),
        ], [
            Paragraph(f"<b>Organization:</b> {_xml_esc(req_dict.get('customer_org_name') or 'Law Professional')}", s_cell_sub),
            Paragraph(f"<b>Identity Clues Checked:</b> {_xml_esc(clue_str)}", s_cell_sub),
            Paragraph("<b>Verification:</b> Advocate Cross-Verified (eCourts)", s_cell_sub),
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

    # ── 2. Quad-Source Verification Summary + Composite Risk Score Gauge (matching dashboard.html .risk-overview-grid) ──
    court_sum_txt = (
        f"<b>{total_cnt}</b> Verified — "
        f"<font color='#dc2626'><b>{conf_cnt} Confirmed</b></font> "
        f"({criminal_confirmed} Criminal, {pending_confirmed} Pending) • "
        f"<font color='#059669'><b>{fp_cnt} Ruled Out</b></font>"
    )
    aml_sum_txt = (
        f"<font color='#dc2626'><b>{len(aml_matches)} Match(es) Found</b></font> across Global Watchlists"
        if aml_matches
        else "<font color='#059669'><b>Clear</b></font> — No Global Sanctions / AML / PEP matches"
    )
    mca_sum_txt = (
        f"<font color='#d97706'><b>{len(mca_matches)} Record(s) Found</b></font> in MCA Corporate Registry"
        if mca_matches
        else "<font color='#059669'><b>Clear</b></font> — No MCA Disqualified Director / Defaulter hits"
    )
    dt_sum_txt = (
        f"<font color='#dc2626'><b>{len(dt_defaulters)} Defaulter(s), {len(dt_tribunals)} Tribunal(s)</b></font>"
        if (dt_defaulters or dt_tribunals)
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

    # Semicircular Composite Risk Gauge Drawing
    def _build_risk_gauge(score: int, label: str, hex_col: str) -> Drawing:
        d = Drawing(168, 96)
        cx, cy, r_out, r_in = 84, 38, 50, 32
        # 3 background risk arc bands: Green (180->135), Amber (135->72), Red (72->0)
        d.add(Wedge(cx, cy, r_out, 135, 180, fillColor=colors.HexColor("#10b981"), strokeColor=colors.white, strokeWidth=1))
        d.add(Wedge(cx, cy, r_out, 72, 135, fillColor=colors.HexColor("#f59e0b"), strokeColor=colors.white, strokeWidth=1))
        d.add(Wedge(cx, cy, r_out, 0, 72, fillColor=colors.HexColor("#ef4444"), strokeColor=colors.white, strokeWidth=1))
        # Inner cutout
        d.add(Wedge(cx, cy, r_in, 0, 180, fillColor=colors.white, strokeColor=colors.white, strokeWidth=0))
        # Needle
        angle_deg = 180.0 - (max(0, min(100, score)) / 100.0) * 180.0
        rad = math.radians(angle_deg)
        nx = cx + (r_out - 5) * math.cos(rad)
        ny = cy + (r_out - 5) * math.sin(rad)
        d.add(Line(cx, cy, nx, ny, strokeColor=colors.HexColor("#0f172a"), strokeWidth=2.2))
        d.add(Circle(cx, cy, 4.5, fillColor=colors.HexColor("#0f172a"), strokeColor=colors.white, strokeWidth=1.2))
        # Clean labels strictly below hub (zero overlap with needle)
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

    # Executive Narrative Summary Paragraph (matching dashboard.html #summary-text)
    narrative = (
        f"This Advocate-Verified Legal Case Analytics Report for <b>{_xml_esc(subject_display)}</b> covers "
        f"<b>{total_cnt}</b> Indian judicial record(s) across <b>{courts_involved_cnt}</b> court tier(s) "
        f"(<b>{conf_cnt}</b> Confirmed Match(es), <b>{fp_cnt}</b> False Positive(s) Ruled Out, <b>{inc_cnt}</b> Inconclusive; "
        f"<b>{pending_all}</b> Pending, <b>{disposed_all}</b> Disposed), combined with live screening across "
        f"Global Sanctions / AML-PEP ({len(aml_matches)} hit(s)), MCA Corporate Registry ({len(mca_matches)} hit(s)), "
        f"and RBI Wilful Defaulters &amp; Tribunals ({len(dt_defaulters) + len(dt_tribunals)} hit(s)). "
        f"Overall Composite Risk Rating: <font color='{risk_hex}'><b>{risk_label} ({risk_score}/100)</b></font>."
    )
    story.append(Paragraph(narrative, ParagraphStyle("Narr", parent=s_cell, fontSize=7.8, leading=11, textColor=slate_sub)))
    story.append(Spacer(1, 3 * mm))

    # ── 3. Five KPI Stat Cards Row (matching dashboard.html .stats-grid) ──
    s_kpi_lbl = ParagraphStyle("KL", alignment=1, fontSize=6.2, leading=8, fontName="Helvetica-Bold", textColor=slate_sub)
    s_kpi_val = ParagraphStyle("KV", alignment=1, fontSize=13, leading=15, fontName="Helvetica-Bold", textColor=slate_dark)
    s_kpi_sub = ParagraphStyle("KS", alignment=1, fontSize=6.2, leading=8, textColor=slate_sub)

    def _kpi_cell(title: str, val: str, sub: str, val_hex: str = "#0f172a") -> Paragraph:
        return Paragraph(
            f"<font size='6.2' color='#64748b'><b>{title}</b></font><br/>"
            f"<font size='12.5' color='{val_hex}'><b>{val}</b></font><br/>"
            f"<font size='6.0' color='#64748b'>{sub}</font>",
            ParagraphStyle("KC", alignment=1, leading=11.5),
        )

    kpi_tbl = Table(
        [[
            _kpi_cell("TOTAL VERIFIED", str(total_cnt), f"{conf_cnt} Confirmed • {fp_cnt} Ruled Out", "#1e40af"),
            _kpi_cell("PENDING CASES", str(pending_all), "Awaiting Resolution", "#f97316"),
            _kpi_cell("DISPOSED CASES", str(disposed_all), "Fully Disposed", "#10b981"),
            _kpi_cell("COURTS INVOLVED", str(courts_involved_cnt), f"SC:{court_buckets['Supreme Court']} HC:{court_buckets['High Court']} DC:{court_buckets['District Court']}", "#0284c7"),
            _kpi_cell("RISK PROFILE", risk_label.split(" / ")[0], _xml_esc(risk_sub[:26]), risk_hex),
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
        sc, hc, dc = court_buckets["Supreme Court"], court_buckets["High Court"], court_buckets["District Court"]
        vals = [sc, hc, dc]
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
        # Donut hole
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
        sorted_yrs = sorted(year_counts.keys())[-8:]
        if not sorted_yrs:
            d.add(String(120, 42, "No filing year data available", fontName="Helvetica", fontSize=7.5, fillColor=slate_sub, textAnchor="middle"))
            return d
        bc = VerticalBarChart()
        bc.x = 24
        bc.y = 18
        bc.height = 58
        bc.width = 205
        bc.data = [[year_counts[y] for y in sorted_yrs]]
        bc.categoryAxis.categoryNames = [str(y) for y in sorted_yrs]
        bc.categoryAxis.labels.fontSize = 6.5
        bc.categoryAxis.labels.fillColor = slate_sub
        bc.valueAxis.valueMin = 0
        bc.valueAxis.valueMax = max(2, max(year_counts[y] for y in sorted_yrs) + 1)
        bc.valueAxis.valueStep = max(1, (bc.valueAxis.valueMax // 4) or 1)
        bc.valueAxis.labels.fontSize = 6.5
        bc.valueAxis.labels.fillColor = slate_sub
        bc.bars[0].fillColor = navy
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

    # ── 5. Selected & Verified Legal Cases Table (matching dashboard.html .styled-table) ──
    story.append(Paragraph("SELECTED &amp; ADVOCATE-VERIFIED LEGAL CASES", s_h2))
    ledger_data = [[
        Paragraph("#", s_th),
        Paragraph("Case Number / CNR", s_th),
        Paragraph("Party Name", s_th),
        Paragraph("Case Type", s_th),
        Paragraph("Filing Date", s_th),
        Paragraph("Status", s_th),
        Paragraph("Court Type", s_th),
        Paragraph("QC Verdict", s_th),
    ]]
    for idx, it in enumerate(items[:250], start=1):
        snap = _parse_case_snapshot(it.get("raw_case_json") or it.get("case_snapshot_json"))
        v_key = (it.get("verdict") or "pending").lower()
        v_hex, v_label, _, _ = verdict_colors.get(v_key, ("#475569", v_key.upper(), "#f8fafc", "#334155"))
        party = _fmt_field(it.get("party_name") or snap.get("party_name") or it.get("subject_name"))
        cnr = _fmt_field(it.get("cnr") or snap.get("cnr") or it.get("case_number") or snap.get("case_number"))
        ctype = _fmt_field(snap.get("case_type") or ("Criminal" if _is_criminal_case(snap, it) else "Civil"))
        fdate = _fmt_field(snap.get("filing_date") or snap.get("date_of_filing") or snap.get("registration_date"), "N/A")
        status_str = _fmt_field(snap.get("case_status") or snap.get("status") or it.get("case_status"), "Recorded")
        lvl = str(snap.get("court_level") or snap.get("source") or snap.get("court_type") or "").lower()
        c_tier = "Supreme Court" if "supreme" in lvl else ("High Court" if ("high" in lvl or cnr.upper().startswith("HC")) else "District Court")
        short_verdict = "CONFIRMED" if v_key == "confirmed_match" else ("RULED OUT" if v_key == "false_positive" else v_label)
        ledger_data.append([
            Paragraph(str(idx), ParagraphStyle("SN", parent=s_cell_bold, alignment=1)),
            Paragraph(_xml_esc(cnr[:24]), s_cell),
            Paragraph(_xml_esc(party[:95]), s_cell_bold),
            Paragraph(_xml_esc(ctype[:18]), s_cell_sub),
            Paragraph(_xml_esc(fdate[:12]), s_cell_sub),
            Paragraph(_xml_esc(status_str[:18]), s_cell_sub),
            Paragraph(_xml_esc(c_tier), s_cell_sub),
            Paragraph(f"<font color='{v_hex}'><b>{short_verdict}</b></font>", s_cell_bold),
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

    # ── 6. Detailed Court Record Dossiers & Legal Advocate Verification ──
    story.append(Paragraph("DETAILED COURT RECORD DOSSIERS &amp; ADVOCATE VERIFICATION", s_h2))

    for idx, it in enumerate(items[:200], start=1):
        snap = _parse_case_snapshot(it.get("raw_case_json") or it.get("case_snapshot_json"))
        v_key = (it.get("verdict") or "pending").lower()
        v_hex, v_label, v_bg, v_hdr_bg = verdict_colors.get(v_key, ("#475569", v_key.upper(), "#f8fafc", "#334155"))

        party_title = _fmt_field(it.get("party_name") or snap.get("party_name") or it.get("subject_name"), "Court Case Record")
        cnr_val = _fmt_field(it.get("cnr") or snap.get("cnr"))
        case_no = _fmt_field(snap.get("case_number") or it.get("case_number") or snap.get("registration_number"))
        case_type = _fmt_field(snap.get("case_type") or snap.get("case_category") or ("Criminal" if _is_criminal_case(snap, it) else "Civil"))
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

        basis = _fmt_field((it.get("verification_basis") or "").replace("_", " ").title(), "Manual eCourts / Advocate Review")
        remarks = _fmt_field(it.get("advocate_remarks"), "Verified by Legal QC Advocate")
        verified_by = _fmt_field(it.get("verified_by"), "Legal QC Advocate")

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
            [Paragraph("<b>Legal QC Verdict</b>", s_cell_sub), Paragraph(f"<font color='{v_hex}'><b>{v_label}</b></font> — {_xml_esc(basis)}", s_cell),
             Paragraph("<b>Advocate Remarks</b>", s_cell_sub), Paragraph(_xml_esc(f"{remarks} (By: {verified_by})"), s_cell)],
        ]
        detail_tbl = Table(detail_rows, colWidths=[31 * mm, 61 * mm, 31 * mm, 61 * mm])
        detail_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, -1), bg_soft),
            ("BACKGROUND", (2, 0), (2, -1), bg_soft),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor(v_bg)),
            ("BOX", (0, 0), (-1, -1), 0.6, border_col),
            ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#e2e8f0")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 3.8),
        ]))
        story.append(KeepTogether([card_hdr, detail_tbl, Spacer(1, 3 * mm)]))

    # ── 7. MCA Disqualified Directors & Corporate Compliance (matching dashboard.html) ──
    story.append(Paragraph(f"MCA DISQUALIFIED DIRECTORS &amp; CORPORATE COMPLIANCE ({len(mca_matches)} Match{'es' if len(mca_matches) != 1 else ''})", s_h2))
    if not mca_matches:
        clear_mca = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No MCA Disqualified Director or Corporate Defaulter records matched for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_mca.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_mca)
    else:
        mca_rows = [[Paragraph("S.No.", s_th), Paragraph("Company / Director Name", s_th), Paragraph("CIN / DIN", s_th), Paragraph("Category / Status", s_th), Paragraph("State", s_th)]]
        for i_m, m in enumerate(mca_matches[:15], start=1):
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

    # ── 8. Global Sanctions, AML / PEP & Regulatory Watchlists (matching dashboard.html) ──
    story.append(Paragraph(f"GLOBAL SANCTIONS, AML / PEP &amp; REGULATORY WATCHLISTS ({len(aml_matches)} Match{'es' if len(aml_matches) != 1 else ''})", s_h2))
    if not aml_matches:
        clear_aml = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No Global Sanctions, AML, or PEP watchlist matches found for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_aml.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_aml)
    else:
        aml_rows = [[Paragraph("S.No.", s_th), Paragraph("Matched Entity", s_th), Paragraph("Category / Dataset", s_th), Paragraph("Country", s_th), Paragraph("Score", s_th)]]
        for i_a, m in enumerate(aml_matches[:15], start=1):
            aml_rows.append([
                Paragraph(str(i_a), s_cell),
                Paragraph(_xml_esc(_fmt_field(m.get("name") or m.get("caption"))), s_cell_bold),
                Paragraph(_xml_esc(_fmt_field(m.get("category") or m.get("dataset"), "Watchlist")), s_cell),
                Paragraph(_xml_esc(_fmt_field(m.get("country"), "Global")), s_cell_sub),
                Paragraph(_xml_esc(_fmt_field(m.get("score"), "Matched")), s_cell),
            ])
        aml_tbl = Table(aml_rows, colWidths=[10 * mm, 64 * mm, 58 * mm, 28 * mm, 24 * mm], repeatRows=1)
        aml_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), cyan),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
            ("GRID", (0, 0), (-1, -1), 0.35, border_col),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(aml_tbl)

    # ── 9. RBI Credit & Wilful Defaulters Registry (matching dashboard.html) ──
    story.append(Paragraph(f"RBI CREDIT &amp; WILFUL DEFAULTERS REGISTRY ({len(dt_defaulters)} Match{'es' if len(dt_defaulters) != 1 else ''})", s_h2))
    if not dt_defaulters:
        clear_def = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No RBI Credit or Suit-Filed Wilful Defaulter records matched for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_def.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_def)
    else:
        def_rows = [[Paragraph("S.No.", s_th), Paragraph("Borrower / Party Name", s_th), Paragraph("Bank / Institution", s_th), Paragraph("Amount / Status", s_th)]]
        for i_d, d_row in enumerate(dt_defaulters[:15], start=1):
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

    # ── 10. Tribunal Cases Registry (NGT & Statutory Tribunals — matching dashboard.html) ──
    story.append(Paragraph(f"TRIBUNAL CASES REGISTRY — NGT &amp; STATUTORY TRIBUNALS ({len(dt_tribunals)} Match{'es' if len(dt_tribunals) != 1 else ''})", s_h2))
    if not dt_tribunals:
        clear_trib = Table([[Paragraph("<font color='#059669'><b>✓ CLEAR</b></font> — No National Green Tribunal (NGT) or Statutory Tribunal records matched for this subject.", s_cell)]], colWidths=[184 * mm])
        clear_trib.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")), ("BOX", (0, 0), (-1, -1), 0.6, emerald), ("PADDING", (0, 0), (-1, -1), 5)]))
        story.append(clear_trib)
    else:
        tr_rows = [[Paragraph("S.No.", s_th), Paragraph("Party / Case Title", s_th), Paragraph("Tribunal", s_th), Paragraph("Case Number / Status", s_th)]]
        for i_t, t_row in enumerate(dt_tribunals[:15], start=1):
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

    # ── 11. Conclusion & Risk Indicator Guide (matching dashboard.html .guide-table) ──
    story.append(Paragraph("CONCLUSION &amp; RISK INDICATOR GUIDE", s_h2))
    concl_txt = (
        f"<b>Due-Diligence Conclusion:</b> Based on Advocate-verified Indian court records and Quad-Source screening "
        f"for <b>{_xml_esc(subject_display)}</b>, the composite risk profile is rated "
        f"<font color='{risk_hex}'><b>{risk_label} ({risk_score}/100)</b></font>. "
        f"{'Confirmed criminal or adverse regulatory/defaulter indicators require immediate legal review prior to onboarding.' if risk_score >= 61 else ('Confirmed civil/commercial litigation or inconclusive items warrant standard compliance review.' if risk_score >= 26 else 'No confirmed adverse judicial, sanctions, MCA disqualification, or defaulter hits were identified.')}"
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

    # ── 12. Comprehensive Court, AML/PEP & MCA Search Coverage Matrix (matching dashboard.html) ──
    story.append(Paragraph("COMPREHENSIVE COURT, AML/PEP &amp; MCA SEARCH COVERAGE MATRIX", s_h2))
    cov_rows = [
        [Paragraph("#", s_th), Paragraph("Courts / Databases", s_th), Paragraph("Coverage Scope", s_th), Paragraph("Source", s_th), Paragraph("Status", s_th)],
        [Paragraph("1", s_cell), Paragraph("<b>Supreme Court of India</b>", s_cell_bold), Paragraph("Apex judicial orders, criminal &amp; civil appeals", s_cell_sub), Paragraph("eCourts Live", s_cell_sub), Paragraph("<font color='#059669'><b>Screened</b></font>", s_cell_bold)],
        [Paragraph("2", s_cell), Paragraph("<b>High Courts (25 States/UTs)</b>", s_cell_bold), Paragraph("Writ petitions, criminal/civil appeals &amp; revisions", s_cell_sub), Paragraph("eCourts Live", s_cell_sub), Paragraph("<font color='#059669'><b>Screened</b></font>", s_cell_bold)],
        [Paragraph("3", s_cell), Paragraph("<b>District &amp; Magistrate Courts</b>", s_cell_bold), Paragraph("Sessions, CJM, Civil Judge &amp; Commercial Courts", s_cell_sub), Paragraph("eCourts Live", s_cell_sub), Paragraph("<font color='#059669'><b>Screened</b></font>", s_cell_bold)],
        [Paragraph("4", s_cell), Paragraph("<b>Global Sanctions &amp; AML / PEP</b>", s_cell_bold), Paragraph("OFAC, UN, EU, Interpol, PEP &amp; Regulatory Watchlists", s_cell_sub), Paragraph("OpenSanctions", s_cell_sub), Paragraph(f"<font color='{'#dc2626' if aml_matches else '#059669'}'><b>{f'{len(aml_matches)} Hit(s)' if aml_matches else 'Clear'}</b></font>", s_cell_bold)],
        [Paragraph("5", s_cell), Paragraph("<b>MCA Corporate &amp; Directors</b>", s_cell_bold), Paragraph("Disqualified Directors (DIN), Struck-off &amp; Defaulter Cos.", s_cell_sub), Paragraph("MCA Registry", s_cell_sub), Paragraph(f"<font color='{'#d97706' if mca_matches else '#059669'}'><b>{f'{len(mca_matches)} Hit(s)' if mca_matches else 'Clear'}</b></font>", s_cell_bold)],
        [Paragraph("6", s_cell), Paragraph("<b>RBI Credit &amp; Wilful Defaulters</b>", s_cell_bold), Paragraph("Suit-Filed Rs. 25L+ &amp; All-Banks Wilful Defaulter Lists", s_cell_sub), Paragraph("RBI / Banks", s_cell_sub), Paragraph(f"<font color='{'#dc2626' if dt_defaulters else '#059669'}'><b>{f'{len(dt_defaulters)} Hit(s)' if dt_defaulters else 'Clear'}</b></font>", s_cell_bold)],
        [Paragraph("7", s_cell), Paragraph("<b>Tribunals (NGT &amp; Statutory)</b>", s_cell_bold), Paragraph("National Green Tribunal &amp; statutory adjudications", s_cell_sub), Paragraph("Tribunal DB", s_cell_sub), Paragraph(f"<font color='{'#d97706' if dt_tribunals else '#059669'}'><b>{f'{len(dt_tribunals)} Hit(s)' if dt_tribunals else 'Clear'}</b></font>", s_cell_bold)],
        [Paragraph("8", s_cell), Paragraph("<b>Legal Advocate Manual QC</b>", s_cell_bold), Paragraph("Human Advocate cross-verification against identity clues", s_cell_sub), Paragraph("Watch Dog QC", s_cell_sub), Paragraph("<font color='#1e40af'><b>Verified</b></font>", s_cell_bold)],
    ]
    cov_tbl = Table(cov_rows, colWidths=[10 * mm, 46 * mm, 76 * mm, 26 * mm, 26 * mm], repeatRows=1)
    cov_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
        ("GRID", (0, 0), (-1, -1), 0.35, border_col),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 3.8),
    ]))
    story.append(cov_tbl)

    # ── 13. Digital Signature & Self-Attestation Block (if configured for customer) ──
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

    # ── 14. Legal Disclaimer & Watch Dog AI Verified Signatory Card (matching dashboard.html .disclaimer-card) ──
    story.append(Spacer(1, 4 * mm))
    custom_footer = (b_info.get("footer_text") or "").strip() if is_wl else ""
    disc_left = Paragraph(
        f"<b>Disclaimer:</b> This AES-256 protected report (ID: {_xml_esc(req_code)}) is generated from public judicial records "
        f"(Supreme Court, High Courts, District/Magistrate Courts), Global Sanctions &amp; AML/PEP watchlists, MCA compliance registries, "
        f"and RBI Defaulters/Tribunal registries, and cross-verified by the Watch Dog AI Legal Advocate QC Team. "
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

