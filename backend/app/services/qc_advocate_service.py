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


def generate_qc_verified_report_pdf(
    req_dict: Dict[str, Any],
    items: List[Dict[str, Any]],
    progress: Dict[str, Any],
    admin_qa_notes: str = "",
    approved_by: str = "",
    branding: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    Generates an executive, audit-grade Legal QC Verified Report PDF using ReportLab.
    Automatically applies Enterprise White-Label Company Logo & Brand Name when configured.
    """
    import io
    import os
    from xml.sax.saxutils import escape as _xml_esc

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"Legal QC Verified Report — {req_dict.get('request_code', '')}",
    )

    styles = getSampleStyleSheet()
    navy = colors.HexColor("#1e3a8a")
    emerald = colors.HexColor("#059669")
    crimson = colors.HexColor("#b91c1c")
    amber = colors.HexColor("#b45309")
    slate_dark = colors.HexColor("#0f172a")
    slate_sub = colors.HexColor("#475569")
    border_col = colors.HexColor("#cbd5e1")
    bg_soft = colors.HexColor("#f8fafc")

    s_brand = ParagraphStyle("Brand", parent=styles["Normal"], fontSize=14, leading=17, textColor=colors.white, fontName="Helvetica-Bold")
    s_brand_sub = ParagraphStyle("BrandSub", parent=styles["Normal"], fontSize=8, leading=11, textColor=colors.HexColor("#bfdbfe"))
    s_meta_r = ParagraphStyle("MetaR", parent=styles["Normal"], fontSize=8.5, leading=12, textColor=colors.white, alignment=2)
    s_h2 = ParagraphStyle("H2", parent=styles["Normal"], fontSize=10.5, leading=14, textColor=navy, fontName="Helvetica-Bold", spaceBefore=8, spaceAfter=5)
    s_cell = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=7.6, leading=10, textColor=slate_dark)
    s_cell_bold = ParagraphStyle("CellB", parent=styles["Normal"], fontSize=7.8, leading=10.2, textColor=slate_dark, fontName="Helvetica-Bold")
    s_cell_sub = ParagraphStyle("CellSub", parent=styles["Normal"], fontSize=7.2, leading=9.5, textColor=slate_sub)
    s_th = ParagraphStyle("TH", parent=styles["Normal"], fontSize=7.8, leading=10, textColor=colors.white, fontName="Helvetica-Bold")
    s_footer = ParagraphStyle("Footer", parent=styles["Normal"], fontSize=7.2, leading=10, textColor=slate_sub)

    story = []

    # 1. Header Banner (Enterprise White-Label or Watch Dog AI)
    b_info = (branding or {}).get("branding") or {}
    is_wl = bool((branding or {}).get("is_enterprise_whitelabel"))
    brand_title = (b_info.get("brand_name") or "").strip() if is_wl else "WATCH DOG AI"
    if not brand_title:
        brand_title = "WATCH DOG AI"
    brand_sub = (b_info.get("brand_subtitle") or "LEGAL DUE DILIGENCE & COURT VERIFICATION").strip() if is_wl else "LEGAL ADVOCATE QC — VERIFIED COURT REPORT"

    left_header = Paragraph(f"<b>{_xml_esc(brand_title)}</b><br/><font size='8' color='#bfdbfe'>{_xml_esc(brand_sub)}</font>", s_brand)
    logo_path = b_info.get("logo_path") if is_wl else None
    if logo_path and os.path.isfile(logo_path):
        try:
            img = RLImage(logo_path, width=36 * mm, height=12 * mm, kind="proportional")
            left_header = Table([[img, left_header]], colWidths=[38 * mm, 76 * mm])
            left_header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
        except Exception:
            pass

    now_str = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    right_header = Paragraph(
        f"<b>LEGAL QC VERIFIED REPORT</b><br/>"
        f"Request ID: {_xml_esc(req_dict.get('request_code') or '—')}<br/>"
        f"Verified On: {_xml_esc(now_str)}",
        s_meta_r,
    )
    header_tbl = Table([[left_header, right_header]], colWidths=[116 * mm, 66 * mm])
    header_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), navy),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(header_tbl)
    story.append(Spacer(1, 5 * mm))

    # 2. Subject & Customer Details Box
    clues = {}
    try:
        clues = json.loads(req_dict.get("clues_json") or "{}")
    except Exception:
        clues = {}
    clue_str = " • ".join(f"{k.replace('_', ' ').title()}: {v}" for k, v in clues.items() if v) or "None provided"

    jurisdiction = ", ".join(p for p in [req_dict.get("district_name"), req_dict.get("state_name")] if p) or "All India"
    meta_rows = [
        [
            Paragraph("<b>Searched Subject / Query:</b>", s_cell_sub),
            Paragraph(f"<b>{_xml_esc(req_dict.get('search_query') or 'Batch Verification')}</b>", s_cell_bold),
            Paragraph("<b>Jurisdiction:</b>", s_cell_sub),
            Paragraph(_xml_esc(jurisdiction), s_cell),
        ],
        [
            Paragraph("<b>Requested By:</b>", s_cell_sub),
            Paragraph(_xml_esc(f"{req_dict.get('customer_name') or ''} ({req_dict.get('customer_email') or ''})"), s_cell),
            Paragraph("<b>Organization:</b>", s_cell_sub),
            Paragraph(_xml_esc(req_dict.get("customer_org_name") or "Law Professional"), s_cell),
        ],
        [
            Paragraph("<b>Identity Clues:</b>", s_cell_sub),
            Paragraph(_xml_esc(clue_str), s_cell),
            Paragraph("<b>Approved By:</b>", s_cell_sub),
            Paragraph(_xml_esc(approved_by or "Watch Dog AI Legal QC Head"), s_cell),
        ],
    ]
    meta_tbl = Table(meta_rows, colWidths=[34 * mm, 64 * mm, 26 * mm, 58 * mm])
    meta_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), bg_soft),
                ("BOX", (0, 0), (-1, -1), 0.75, border_col),
                ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#e2e8f0")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(meta_tbl)
    story.append(Spacer(1, 4 * mm))

    # 3. Executive Verdict KPI Row
    total_cnt = progress.get("total_cases", len(items))
    conf_cnt = progress.get("confirmed_count", 0)
    fp_cnt = progress.get("false_positive_count", 0)
    inc_cnt = progress.get("inconclusive_count", 0)

    kpi_tbl = Table(
        [
            [
                Paragraph(f"<font size='7.5' color='#475569'><b>TOTAL VERIFIED</b></font><br/><font size='13' color='#1e3a8a'><b>{total_cnt}</b></font>", ParagraphStyle("K1", alignment=1, leading=15)),
                Paragraph(f"<font size='7.5' color='#b91c1c'><b>CONFIRMED MATCHES</b></font><br/><font size='13' color='#b91c1c'><b>{conf_cnt}</b></font>", ParagraphStyle("K2", alignment=1, leading=15)),
                Paragraph(f"<font size='7.5' color='#065f46'><b>FALSE POSITIVES RULED OUT</b></font><br/><font size='13' color='#059669'><b>{fp_cnt}</b></font>", ParagraphStyle("K3", alignment=1, leading=15)),
                Paragraph(f"<font size='7.5' color='#b45309'><b>INCONCLUSIVE</b></font><br/><font size='13' color='#d97706'><b>{inc_cnt}</b></font>", ParagraphStyle("K4", alignment=1, leading=15)),
            ]
        ],
        colWidths=[45.5 * mm] * 4,
    )
    kpi_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#eff6ff")),
                ("BACKGROUND", (1, 0), (1, 0), colors.HexColor("#fef2f2")),
                ("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#ecfdf5")),
                ("BACKGROUND", (3, 0), (3, 0), colors.HexColor("#fffbeb")),
                ("BOX", (0, 0), (-1, -1), 0.75, border_col),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, border_col),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    story.append(kpi_tbl)

    if admin_qa_notes:
        story.append(Spacer(1, 3.5 * mm))
        qa_tbl = Table(
            [[Paragraph(f"<b>Legal QC Head Sign-Off Notes:</b> {_xml_esc(admin_qa_notes)}", s_cell)]],
            colWidths=[182 * mm],
        )
        qa_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ecfdf5")),
                    ("BOX", (0, 0), (-1, -1), 0.75, emerald),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(qa_tbl)

    # 4. Case-by-Case Legal Verification Table
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph("Case-by-Case Legal Advocate Verification Ledger", s_h2))

    table_data = [
        [
            Paragraph("#", s_th),
            Paragraph("Party / Subject", s_th),
            Paragraph("CNR / Case No", s_th),
            Paragraph("Court & State", s_th),
            Paragraph("Legal QC Verdict", s_th),
            Paragraph("Basis & Advocate Remarks", s_th),
        ]
    ]

    verdict_colors = {
        "confirmed_match": ("#b91c1c", "CONFIRMED MATCH"),
        "false_positive": ("#059669", "FALSE POSITIVE"),
        "inconclusive": ("#b45309", "INCONCLUSIVE"),
        "pending": ("#475569", "PENDING"),
    }

    for idx, it in enumerate(items[:500], start=1):
        v_key = (it.get("verdict") or "pending").lower()
        v_hex, v_label = verdict_colors.get(v_key, ("#475569", v_key.upper()))
        court_str = " • ".join(p for p in [it.get("court_name"), it.get("state_name")] if p) or "—"
        basis_str = (it.get("verification_basis") or "").replace("_", " ").title()
        remarks_str = (it.get("advocate_remarks") or "").strip()
        note_parts = [p for p in [basis_str, remarks_str] if p]
        notes_combined = " — ".join(note_parts) if note_parts else "Verified by Legal QC Advocate"

        table_data.append(
            [
                Paragraph(str(idx), s_cell),
                Paragraph(_xml_esc(it.get("party_name") or it.get("subject_name") or "N/A"), s_cell_bold),
                Paragraph(_xml_esc(it.get("cnr") or it.get("case_number") or "—"), s_cell),
                Paragraph(_xml_esc(court_str), s_cell_sub),
                Paragraph(f"<font color='{v_hex}'><b>{v_label}</b></font>", s_cell_bold),
                Paragraph(_xml_esc(notes_combined), s_cell_sub),
            ]
        )

    case_tbl = Table(
        table_data,
        colWidths=[8 * mm, 42 * mm, 30 * mm, 36 * mm, 26 * mm, 40 * mm],
        repeatRows=1,
    )
    case_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), navy),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, bg_soft]),
                ("BOX", (0, 0), (-1, -1), 0.6, border_col),
                ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#e2e8f0")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 4.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 4.5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4.5),
            ]
        )
    )
    story.append(case_tbl)
    story.append(Spacer(1, 6 * mm))

    # 5. Footer / Legal Disclaimer
    custom_footer = (b_info.get("footer_text") or "").strip() if is_wl else ""
    footer_msg = (
        f"<b>Attestation &amp; Confidentiality Notice:</b> This report was cross-verified by the Watch Dog AI Legal Advocate QC Team "
        f"for Request ID {_xml_esc(req_dict.get('request_code') or '')}. "
        f"{_xml_esc(custom_footer) if custom_footer else 'Compiled from Indian judicial records (eCourts) and verified against submitted subject details.'}"
    )
    story.append(Paragraph(footer_msg, s_footer))

    doc.build(story)
    return buf.getvalue()

