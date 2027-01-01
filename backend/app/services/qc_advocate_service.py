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
    """Delegates to the single unified official Watch Dog AI Legal Case Analytics Report PDF generator."""
    from app.services.report_pdf_service import generate_official_analytics_report_pdf

    clues = {}
    try:
        clues = json.loads(req_dict.get("clues_json") or "{}")
    except Exception:
        clues = {}
    jurisdiction = ", ".join(x for x in [req_dict.get("district_name"), req_dict.get("state_name")] if x) or "All India"
    c_name = req_dict.get("customer_name") or ""
    c_email = req_dict.get("customer_email") or ""
    req_by = f"{c_name} ({c_email})".strip(" ()") or "Customer"

    return generate_official_analytics_report_pdf(
        report_id=req_dict.get("request_code") or "QC-REPORT",
        subject_name=str(req_dict.get("search_query") or "Batch Verification"),
        records=items or [],
        requested_by=req_by,
        organization=str(req_dict.get("customer_org_name") or "Law Professional"),
        jurisdiction=jurisdiction,
        clues=clues,
        branding=branding,
        auto_screen_quad=True,
        is_qc_verified=True,
        qc_progress=progress,
        approved_by=approved_by,
        admin_qa_notes=admin_qa_notes,
    )
