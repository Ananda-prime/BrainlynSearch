"""Legal QC Advocate Verification API — Customer Consent Gate, Auto-Split, Advocate Management & Workbench."""

import json
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.core.security import hash_password, send_qc_notification_email
from app.core.state import (
    get_current_qc_admin,
    get_current_qc_advocate,
    get_current_super_admin,
    get_current_user,
    get_sqlite_conn,
    get_trusted_client_ip,
)
from app.services.qc_advocate_service import (
    auto_split_and_assign_request,
    compute_default_sla,
    generate_qc_verified_report_pdf,
    log_qc_audit,
    recalculate_request_progress,
)

router = APIRouter(prefix="/api/qc", tags=["Legal QC Advocate Verification"])


# ──────────────────────────────────────────────────────────────────────────────
# Pydantic Request Schemas
# ──────────────────────────────────────────────────────────────────────────────
class OwnRiskDisclaimerRequest(BaseModel):
    source_type: str = "single_search"
    search_query: str = ""
    matched_count: int = 0
    report_id: Optional[str] = None


class CreateQCRequestPayload(BaseModel):
    source_type: str = "single_search"  # "single_search" | "batch_screener"
    search_query: str = ""
    state_name: Optional[str] = None
    district_name: Optional[str] = None
    similarity_threshold: Optional[float] = None
    clues: Optional[Dict[str, Any]] = None  # {father_name, age, address, notes}
    cases: List[Dict[str, Any]] = Field(default_factory=list)


class CreateAdvocateRequest(BaseModel):
    email: str
    full_name: str
    password: str
    role: str = "qc_advocate_user"  # "qc_advocate_admin" | "qc_advocate_user"
    phone: Optional[str] = None
    max_daily_capacity: int = Field(default=150, ge=10, le=5000)


class UpdateAdvocateRequest(BaseModel):
    full_name: Optional[str] = None
    role: Optional[str] = None
    is_available: Optional[bool] = None
    is_approved: Optional[bool] = None
    max_daily_capacity: Optional[int] = Field(default=None, ge=10, le=5000)


class ManualAutoSplitRequest(BaseModel):
    advocate_ids: Optional[List[int]] = None


class ReassignTaskRequest(BaseModel):
    target_advocate_id: int
    reason: Optional[str] = None


class ReworkTaskRequest(BaseModel):
    rework_notes: str


class ApproveDispatchRequest(BaseModel):
    admin_qa_notes: Optional[str] = None


class UpdateCaseVerdictRequest(BaseModel):
    verdict: str  # "pending" | "confirmed_match" | "false_positive" | "inconclusive"
    verification_basis: Optional[str] = None
    advocate_remarks: Optional[str] = None


class BulkVerdictRequest(BaseModel):
    item_ids: List[int]
    verdict: str
    verification_basis: Optional[str] = None
    advocate_remarks: Optional[str] = None


# ──────────────────────────────────────────────────────────────────────────────
# Internal Helpers
# ──────────────────────────────────────────────────────────────────────────────
def _get_user_row(conn, email: str) -> Dict[str, Any]:
    cur = conn.cursor()
    cur.execute(
        "SELECT id, email, full_name, role, organization_name, tenant_id FROM users WHERE LOWER(email) = LOWER(?);",
        (email,),
    )
    row = cur.fetchone()
    return dict(row) if row else {"id": None, "email": email, "full_name": email.split("@")[0], "role": "law_professional"}


def _get_qc_admin_emails(conn) -> List[str]:
    cur = conn.cursor()
    cur.execute(
        "SELECT email FROM users WHERE role = 'qc_advocate_admin' AND is_approved = 1;"
    )
    return [r["email"] for r in cur.fetchall() if r["email"]]


def _service_mail_recipients(conn) -> List[str]:
    recipients = []
    svc = (os.getenv("QC_SERVICE_EMAIL") or os.getenv("SALES_INQUIRY_EMAIL") or os.getenv("SMTP_FROM") or "").strip()
    if svc:
        recipients.append(svc)
    for adm in _get_qc_admin_emails(conn):
        if adm not in recipients:
            recipients.append(adm)
    return recipients


def _create_notification(
    conn,
    user_email: str,
    title: str,
    message: str,
    category: str = "qc",
    request_id: Optional[int] = None,
) -> None:
    if not user_email:
        return
    try:
        conn.execute(
            """
            INSERT INTO user_notifications (user_email, title, message, category, request_id, is_read)
            VALUES (?, ?, ?, ?, ?, 0);
            """,
            (user_email.strip().lower(), title[:160], message[:500], category, request_id),
        )
    except Exception:
        pass


@router.get("/notifications")
def get_my_notifications(current_user: str = Depends(get_current_user)):
    """Returns recent in-app notifications and unread count for the logged-in user."""
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, title, message, category, request_id, is_read, created_at
            FROM user_notifications
            WHERE LOWER(user_email) = LOWER(?)
            ORDER BY created_at DESC, id DESC
            LIMIT 25;
            """,
            (current_user,),
        )
        rows = [dict(r) for r in cur.fetchall()]
        unread = sum(1 for r in rows if not r.get("is_read"))
        return {"success": True, "unread_count": unread, "notifications": rows}
    finally:
        conn.close()


class MarkReadPayload(BaseModel):
    notification_id: Optional[int] = None


@router.post("/notifications/mark-read")
def mark_notifications_read(
    req: MarkReadPayload,
    current_user: str = Depends(get_current_user),
):
    """Marks one or all notifications as read for the logged-in user."""
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        if req.notification_id:
            cur.execute(
                "UPDATE user_notifications SET is_read = 1 WHERE id = ? AND LOWER(user_email) = LOWER(?);",
                (req.notification_id, current_user),
            )
        else:
            cur.execute(
                "UPDATE user_notifications SET is_read = 1 WHERE LOWER(user_email) = LOWER(?) AND is_read = 0;",
                (current_user,),
            )
        conn.commit()
        return {"success": True}
    finally:
        conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# 1. Customer Endpoints (Yes/No Gate + My Verification Requests + Report)
# ──────────────────────────────────────────────────────────────────────────────
@router.post("/own-risk-disclaimer")
def log_own_risk_disclaimer(
    req: OwnRiskDisclaimerRequest,
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """Logs explicit customer acknowledgment when downloading unverified potential matches at own risk."""
    client_ip = get_trusted_client_ip(request)
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO qc_own_risk_disclaimers (user_email, source_type, search_query, matched_count, client_ip, report_id)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            (
                current_user,
                req.source_type,
                (req.search_query or "")[:500],
                int(req.matched_count or 0),
                client_ip,
                req.report_id,
            ),
        )
        conn.commit()
        return {"success": True, "logged": True, "disclaimer_id": cur.lastrowid}
    finally:
        conn.close()


@router.post("/requests")
def submit_qc_verification_request(
    req: CreateQCRequestPayload,
    current_user: str = Depends(get_current_user),
):
    """
    Customer clicks 'Yes — Proceed for Legal Team Verification'.
    Persists all matched court records, auto-splits across active qc_advocate_user accounts,
    and dispatches email notifications to the Advocate Service Mail & assigned advocates.
    """
    if not req.cases:
        raise HTTPException(status_code=400, detail="At least one matched court record is required for legal verification.")

    conn = get_sqlite_conn()
    try:
        user_row = _get_user_row(conn, current_user)
        ist_now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        request_code = f"QC-{ist_now.strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        total_cases = len(req.cases)
        sla_due = compute_default_sla(total_cases)

        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO qc_requests (
                request_code, customer_user_id, customer_email, customer_name, customer_org_name,
                source_type, search_query, state_name, district_name, similarity_threshold,
                clues_json, total_cases, status, sla_due_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?);
            """,
            (
                request_code,
                user_row.get("id"),
                current_user,
                user_row.get("full_name") or current_user.split("@")[0],
                user_row.get("organization_name") or "Individual / Law Professional",
                req.source_type,
                (req.search_query or "").strip(),
                req.state_name,
                req.district_name,
                req.similarity_threshold,
                json.dumps(req.clues or {}, default=str),
                total_cases,
                sla_due,
            ),
        )
        qc_request_id = cur.lastrowid

        # Insert frozen snapshot of each matched case
        for idx, c in enumerate(req.cases):
            subject = (
                c.get("subject_name")
                or c.get("searched_name")
                or c.get("query")
                or req.search_query
                or f"Subject-{idx + 1}"
            )
            cnr = c.get("cnr_number") or c.get("cnr") or ""
            case_no = c.get("case_number") or c.get("registration_number") or ""
            court = c.get("court_name") or c.get("establishment") or ""
            st = c.get("state_name") or c.get("state") or req.state_name or ""
            dist = c.get("district_name") or c.get("district") or req.district_name or ""
            party = c.get("party_name") or c.get("name") or c.get("petitioner") or "N/A"
            c_status = c.get("case_status") or c.get("status") or "Pending"
            sim = c.get("confidence") or c.get("similarity") or c.get("score")
            try:
                sim_val = float(sim) if sim is not None else None
            except (TypeError, ValueError):
                sim_val = None

            cur.execute(
                """
                INSERT INTO qc_case_items (
                    qc_request_id, subject_name, cnr, case_number, court_name,
                    state_name, district_name, party_name, case_status,
                    similarity_score, raw_case_json, verdict
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending');
                """,
                (
                    qc_request_id,
                    str(subject)[:250],
                    str(cnr)[:120],
                    str(case_no)[:120],
                    str(court)[:300],
                    str(st)[:120],
                    str(dist)[:120],
                    str(party)[:500],
                    str(c_status)[:120],
                    sim_val,
                    json.dumps(c, default=str),
                ),
            )

        log_qc_audit(
            conn,
            actor_email=current_user,
            actor_role=user_row.get("role") or "law_professional",
            action="qc_request_submitted",
            qc_request_id=qc_request_id,
            details={"request_code": request_code, "total_cases": total_cases, "source_type": req.source_type},
        )

        # Auto-split & assign across active qc_advocate_user accounts
        split_res = auto_split_and_assign_request(
            conn,
            qc_request_id=qc_request_id,
            assigned_by="system_auto_splitter",
            actor_role="system",
        )

        # Send service email notification to Legal Advocate Team
        svc_recipients = _service_mail_recipients(conn)
        clues_html = ""
        if req.clues:
            clue_pairs = [f"<li><strong>{k.replace('_', ' ').title()}:</strong> {v}</li>" for k, v in req.clues.items() if v]
            if clue_pairs:
                clues_html = f"<p><strong>Customer Provided Clues:</strong></p><ul>{''.join(clue_pairs)}</ul>"

        slice_summary_html = (
            f"<p>Auto-split across <strong>{len(split_res.get('slices', []))}</strong> advocate(s).</p>"
            if split_res.get("assigned")
            else "<p style='color:#b45309;'><strong>Action Needed:</strong> No active advocates were available; request is in the unassigned queue.</p>"
        )
        mail_res = send_qc_notification_email(
            to_emails=svc_recipients,
            subject=f"[Legal QC Request {request_code}] {total_cases} Case(s) Pending Verification — {req.search_query or 'Batch'}",
            html_body=f"""
                <div style="font-family:Arial,sans-serif;max-width:640px;margin:auto;border:1px solid #e2e8f0;border-radius:10px;padding:20px;">
                    <h2 style="color:#1e3a8a;margin-top:0;">New Legal Verification Request: {request_code}</h2>
                    <p><strong>Customer:</strong> {user_row.get('full_name') or current_user} ({current_user})</p>
                    <p><strong>Organization:</strong> {user_row.get('organization_name') or 'Individual'}</p>
                    <p><strong>Query / Subject:</strong> {req.search_query or 'Batch Screener'} ({req.state_name or 'All States'})</p>
                    <p><strong>Total Potential Matches:</strong> {total_cases}</p>
                    {clues_html}
                    {slice_summary_html}
                    <p style="font-size:12px;color:#64748b;">Please sign in to the Watch Dog AI Legal QC Dashboard to review and process this request.</p>
                </div>
            """,
        )
        cur.execute(
            "UPDATE qc_requests SET service_mail_sent = ? WHERE id = ?;",
            (1 if mail_res.get("sent") else 0, qc_request_id),
        )

        # Notify each assigned advocate (email + in-app bell)
        for adm_em in _get_qc_admin_emails(conn):
            _create_notification(
                conn,
                adm_em,
                f"New Verification Request: {request_code}",
                f"{user_row.get('full_name') or current_user} submitted {total_cases} case(s) for '{req.search_query or 'Batch'}'.",
                category="qc_new",
                request_id=qc_request_id,
            )
        for sl in split_res.get("slices", []):
            _create_notification(
                conn,
                sl["advocate_email"],
                f"New Slice Assigned: {request_code}",
                f"{sl['assigned_count']} case(s) (Slice #{sl['slice_index']}) assigned to your QC Workbench.",
                category="qc_assigned",
                request_id=qc_request_id,
            )
            send_qc_notification_email(
                to_emails=[sl["advocate_email"]],
                subject=f"[Task Assigned] {request_code} — {sl['assigned_count']} Case(s) Assigned to You",
                html_body=f"""
                    <div style="font-family:Arial,sans-serif;max-width:600px;margin:auto;border:1px solid #e2e8f0;border-radius:10px;padding:20px;">
                        <h3 style="color:#1e3a8a;margin-top:0;">New QC Verification Slice Assigned</h3>
                        <p>Hello <strong>{sl['advocate_name']}</strong>,</p>
                        <p>You have been assigned <strong>{sl['assigned_count']} case record(s)</strong> from Request <strong>{request_code}</strong> (Slice #{sl['slice_index']}).</p>
                        <p>Please open your <strong>QC Advocate Workbench</strong> in Watch Dog AI to verify these records and submit your slice.</p>
                    </div>
                """,
            )

        conn.commit()
        return {
            "success": True,
            "request_id": qc_request_id,
            "request_code": request_code,
            "status": "assigned" if split_res.get("assigned") else "queued",
            "total_cases": total_cases,
            "assigned_slices": split_res.get("slices", []),
            "service_mail_sent": bool(mail_res.get("sent")),
            "message": "Your case list has been submitted to our Legal Verification Team. We will cross-verify and share the verified report shortly.",
        }
    finally:
        conn.close()


@router.get("/my-requests")
def get_my_qc_requests(current_user: str = Depends(get_current_user)):
    """Returns all Legal QC Verification requests submitted by the currently logged-in customer."""
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, request_code, source_type, search_query, state_name, district_name,
                   total_cases, completed_cases, confirmed_count, false_positive_count,
                   inconclusive_count, status, sla_due_at, created_at, completed_at, delivered_at,
                   admin_qa_notes
            FROM qc_requests
            WHERE LOWER(customer_email) = LOWER(?)
            ORDER BY created_at DESC;
            """,
            (current_user,),
        )
        rows = [dict(r) for r in cur.fetchall()]
        return {"success": True, "requests": rows}
    finally:
        conn.close()


@router.get("/requests/{request_id}/report")
def get_verified_qc_report(request_id: int, current_user: str = Depends(get_current_user)):
    """
    Returns the consolidated Legal QC Verified Report payload for the customer (once delivered)
    or for QC Admin / Super Admin at any time.
    """
    conn = get_sqlite_conn()
    try:
        user_row = _get_user_row(conn, current_user)
        role = (user_row.get("role") or "law_professional").lower()
        cur = conn.cursor()
        cur.execute("SELECT * FROM qc_requests WHERE id = ?;", (request_id,))
        req_row = cur.fetchone()
        if not req_row:
            raise HTTPException(status_code=404, detail="Verification request not found.")
        req_dict = dict(req_row)

        is_internal = role in ("super_admin", "qc_advocate_admin")
        is_owner = (req_dict.get("customer_email") or "").lower() == current_user.lower()
        if not (is_internal or is_owner):
            raise HTTPException(status_code=403, detail="You do not have permission to view this report.")
        if is_owner and not is_internal and req_dict.get("status") != "delivered":
            raise HTTPException(status_code=400, detail="This verification report is still being processed by our Legal Team.")

        cur.execute(
            """
            SELECT id, subject_name, cnr, case_number, court_name, state_name, district_name,
                   party_name, case_status, similarity_score, verdict, verification_basis,
                   advocate_remarks, verified_by, verified_at
            FROM qc_case_items
            WHERE qc_request_id = ?
            ORDER BY
                CASE verdict
                    WHEN 'confirmed_match' THEN 1
                    WHEN 'inconclusive' THEN 2
                    WHEN 'false_positive' THEN 3
                    ELSE 4
                END,
                id ASC;
            """,
            (request_id,),
        )
        items = [dict(r) for r in cur.fetchall()]
        clues = {}
        try:
            clues = json.loads(req_dict.get("clues_json") or "{}")
        except Exception:
            clues = {}

        return {
            "success": True,
            "report": {
                "reportId": req_dict["request_code"],
                "verificationMode": "qc_verified",
                "requestId": req_dict["id"],
                "query": req_dict.get("search_query") or "Batch Verification",
                "state": req_dict.get("state_name") or "",
                "district": req_dict.get("district_name") or "",
                "customerName": req_dict.get("customer_name") or req_dict.get("customer_email"),
                "customerOrg": req_dict.get("customer_org_name") or "",
                "clues": clues,
                "status": req_dict.get("status"),
                "generatedAt": req_dict.get("delivered_at") or req_dict.get("completed_at") or req_dict.get("created_at"),
                "adminQaNotes": req_dict.get("admin_qa_notes") or "",
                "summary": {
                    "total": req_dict.get("total_cases") or len(items),
                    "completed": req_dict.get("completed_cases") or 0,
                    "confirmed": req_dict.get("confirmed_count") or 0,
                    "false_positive": req_dict.get("false_positive_count") or 0,
                    "inconclusive": req_dict.get("inconclusive_count") or 0,
                },
                "courts": items,
                "totalCourts": req_dict.get("total_cases") or len(items),
                "aml": [],
                "mca": [],
                "defaulters": [],
                "tribunals": [],
            },
        }
    finally:
        conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# 2. Super Admin & QC Admin — Advocate Management
# ──────────────────────────────────────────────────────────────────────────────
@router.get("/advocates")
def list_advocates(admin_email: str = Depends(get_current_qc_admin)):
    """Lists all internal qc_advocate_admin and qc_advocate_user accounts with live workload stats."""
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT u.id, u.email, u.full_name, u.role, u.phone, u.is_approved,
                   COALESCE(u.is_available, 1) AS is_available,
                   COALESCE(u.max_daily_capacity, 150) AS max_daily_capacity,
                   u.created_at, u.last_seen_at,
                   (SELECT COUNT(*) FROM qc_tasks t WHERE t.advocate_user_id = u.id AND t.status IN ('assigned', 'in_progress', 'rework_requested')) AS active_tasks,
                   (SELECT COUNT(*) FROM qc_case_items ci WHERE ci.advocate_user_id = u.id AND ci.verdict = 'pending') AS pending_cases,
                   (SELECT COUNT(*) FROM qc_case_items ci WHERE ci.advocate_user_id = u.id AND ci.verdict != 'pending') AS completed_cases,
                   (SELECT COUNT(*) FROM qc_case_items ci WHERE ci.advocate_user_id = u.id AND ci.verdict = 'confirmed_match') AS confirmed_cases,
                   (SELECT COUNT(*) FROM qc_case_items ci WHERE ci.advocate_user_id = u.id AND ci.verdict = 'false_positive') AS false_positive_cases
            FROM users u
            WHERE u.role IN ('qc_advocate_admin', 'qc_advocate_user')
            ORDER BY CASE u.role WHEN 'qc_advocate_admin' THEN 1 ELSE 2 END, u.created_at DESC;
            """
        )
        advocates = []
        for r in cur.fetchall():
            d = dict(r)
            d["is_approved"] = bool(d["is_approved"])
            d["is_available"] = bool(d["is_available"])
            advocates.append(d)
        return {"success": True, "advocates": advocates}
    finally:
        conn.close()


@router.post("/advocates")
def create_advocate_account(
    req: CreateAdvocateRequest,
    super_admin_email: str = Depends(get_current_super_admin),
):
    """Creates a new qc_advocate_admin or qc_advocate_user strictly inside Super Admin's internal company."""
    role = (req.role or "qc_advocate_user").strip().lower()
    if role not in ("qc_advocate_admin", "qc_advocate_user"):
        raise HTTPException(status_code=400, detail="Role must be 'qc_advocate_admin' or 'qc_advocate_user'.")
    email = (req.email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Valid email address is required.")
    if not req.password or len(req.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="A user with this email already exists.")

        pwd_hash = hash_password(req.password)
        cur.execute(
            """
            INSERT INTO users (
                email, password_hash, full_name, phone, role,
                tenant_id, organization_name, organization_domain,
                is_approved, subscription_status, plan_tier,
                is_available, max_daily_capacity
            )
            VALUES (?, ?, ?, ?, ?, 'watchdog_internal', 'Watch Dog AI Legal QC', 'watchdogai.in', 1, 'purchased', 'enterprise', 1, ?);
            """,
            (email, pwd_hash, req.full_name.strip(), req.phone, role, int(req.max_daily_capacity)),
        )
        new_id = cur.lastrowid
        log_qc_audit(
            conn,
            actor_email=super_admin_email,
            actor_role="super_admin",
            action="advocate_created",
            details={"advocate_id": new_id, "email": email, "role": role},
        )
        conn.commit()
        return {
            "success": True,
            "advocate": {
                "id": new_id,
                "email": email,
                "full_name": req.full_name.strip(),
                "role": role,
                "is_available": True,
                "max_daily_capacity": int(req.max_daily_capacity),
            },
        }
    finally:
        conn.close()


@router.put("/advocates/{user_id}")
def update_advocate_account(
    user_id: int,
    req: UpdateAdvocateRequest,
    caller_email: str = Depends(get_current_qc_admin),
):
    """Updates advocate availability, capacity, or role (role/admin changes restricted to super_admin)."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        caller_role = (caller.get("role") or "").lower()
        cur = conn.cursor()
        cur.execute("SELECT id, email, role FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target or target["role"] not in ("qc_advocate_admin", "qc_advocate_user"):
            raise HTTPException(status_code=404, detail="Advocate account not found.")

        if caller_role != "super_admin":
            if target["role"] == "qc_advocate_admin" or (req.role and req.role != target["role"]):
                raise HTTPException(status_code=403, detail="Only Super Admin can modify QC Advocate Admin accounts or change roles.")

        updates = []
        params = []
        if req.full_name is not None:
            updates.append("full_name = ?")
            params.append(req.full_name.strip())
        if req.role is not None:
            if req.role not in ("qc_advocate_admin", "qc_advocate_user"):
                raise HTTPException(status_code=400, detail="Invalid advocate role.")
            updates.append("role = ?")
            params.append(req.role)
        if req.is_available is not None:
            updates.append("is_available = ?")
            params.append(1 if req.is_available else 0)
        if req.is_approved is not None:
            updates.append("is_approved = ?")
            params.append(1 if req.is_approved else 0)
        if req.max_daily_capacity is not None:
            updates.append("max_daily_capacity = ?")
            params.append(int(req.max_daily_capacity))

        if updates:
            params.append(user_id)
            cur.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?;", params)
            log_qc_audit(
                conn,
                actor_email=caller_email,
                actor_role=caller_role,
                action="advocate_updated",
                details={"advocate_id": user_id, "changes": req.model_dump(exclude_none=True)},
            )
            conn.commit()
        return {"success": True}
    finally:
        conn.close()


@router.delete("/advocates/{user_id}")
def delete_advocate_account(
    user_id: int,
    super_admin_email: str = Depends(get_current_super_admin),
):
    """Deletes an advocate account if they have no open pending cases."""
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, email, role FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target or target["role"] not in ("qc_advocate_admin", "qc_advocate_user"):
            raise HTTPException(status_code=404, detail="Advocate account not found.")

        cur.execute(
            "SELECT COUNT(*) AS cnt FROM qc_case_items WHERE advocate_user_id = ? AND verdict = 'pending';",
            (user_id,),
        )
        pending = int(cur.fetchone()["cnt"] or 0)
        if pending > 0:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot delete advocate with {pending} pending case(s). Reassign their tasks first.",
            )

        cur.execute("DELETE FROM users WHERE id = ?;", (user_id,))
        log_qc_audit(
            conn,
            actor_email=super_admin_email,
            actor_role="super_admin",
            action="advocate_deleted",
            details={"advocate_id": user_id, "email": target["email"]},
        )
        conn.commit()
        return {"success": True}
    finally:
        conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# 3. QC Admin & Super Admin — Task Monitoring, Splitting, Reassign & QA Dispatch
# ──────────────────────────────────────────────────────────────────────────────
@router.get("/admin/requests")
def list_all_qc_requests(
    status: Optional[str] = None,
    caller_email: str = Depends(get_current_qc_admin),
):
    """Lists all customer QC verification requests along with their advocate task slices."""
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        if status and status != "all":
            cur.execute("SELECT * FROM qc_requests WHERE status = ? ORDER BY created_at DESC;", (status,))
        else:
            cur.execute("SELECT * FROM qc_requests ORDER BY created_at DESC;")
        requests_list = [dict(r) for r in cur.fetchall()]

        for r in requests_list:
            cur.execute(
                """
                SELECT id, advocate_user_id, advocate_email, advocate_name, slice_index,
                       assigned_count, completed_count, status, assigned_at, submitted_at, rework_notes
                FROM qc_tasks
                WHERE qc_request_id = ?
                ORDER BY slice_index ASC;
                """,
                (r["id"],),
            )
            r["tasks"] = [dict(t) for t in cur.fetchall()]
            try:
                r["clues"] = json.loads(r.get("clues_json") or "{}")
            except Exception:
                r["clues"] = {}

        # Summary KPIs
        cur.execute(
            """
            SELECT COUNT(*) AS total_requests,
                   SUM(CASE WHEN status IN ('queued', 'assigned', 'in_progress') THEN 1 ELSE 0 END) AS active_requests,
                   SUM(CASE WHEN status = 'pending_qa_review' THEN 1 ELSE 0 END) AS pending_qa,
                   SUM(CASE WHEN status = 'delivered' THEN 1 ELSE 0 END) AS delivered_requests,
                   COALESCE(SUM(total_cases), 0) AS total_cases,
                   COALESCE(SUM(completed_cases), 0) AS completed_cases
            FROM qc_requests;
            """
        )
        kpis = dict(cur.fetchone() or {})
        return {"success": True, "kpis": kpis, "requests": requests_list}
    finally:
        conn.close()


@router.get("/admin/requests/{request_id}")
def get_qc_request_detail(request_id: int, caller_email: str = Depends(get_current_qc_admin)):
    """Detailed view of a single QC request, its advocate slices, case items, and audit trail."""
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM qc_requests WHERE id = ?;", (request_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="QC request not found.")
        req_dict = dict(row)
        try:
            req_dict["clues"] = json.loads(req_dict.get("clues_json") or "{}")
        except Exception:
            req_dict["clues"] = {}

        cur.execute("SELECT * FROM qc_tasks WHERE qc_request_id = ? ORDER BY slice_index ASC;", (request_id,))
        tasks = [dict(t) for t in cur.fetchall()]

        cur.execute("SELECT * FROM qc_case_items WHERE qc_request_id = ? ORDER BY id ASC;", (request_id,))
        items = [dict(i) for i in cur.fetchall()]

        cur.execute("SELECT * FROM qc_audit_logs WHERE qc_request_id = ? ORDER BY created_at DESC LIMIT 50;", (request_id,))
        logs = [dict(l) for l in cur.fetchall()]

        return {"success": True, "request": req_dict, "tasks": tasks, "items": items, "audit_logs": logs}
    finally:
        conn.close()


@router.post("/admin/requests/{request_id}/auto-split")
def trigger_manual_auto_split(
    request_id: int,
    req: ManualAutoSplitRequest,
    caller_email: str = Depends(get_current_qc_admin),
):
    """Triggers auto-splitting for any unassigned cases in a QC request."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        res = auto_split_and_assign_request(
            conn,
            qc_request_id=request_id,
            assigned_by=caller_email,
            actor_role=caller.get("role") or "qc_advocate_admin",
            advocate_ids=req.advocate_ids,
        )
        if res.get("assigned"):
            cur = conn.cursor()
            cur.execute("SELECT request_code, search_query FROM qc_requests WHERE id = ?;", (request_id,))
            req_row = cur.fetchone()
            req_code = req_row["request_code"] if req_row else f"QC-{request_id}"
            for sl in res.get("slices", []):
                _create_notification(
                    conn,
                    sl["advocate_email"],
                    f"Task Allocated: {req_code}",
                    f"You have been allocated {sl['assigned_count']} case(s) (Slice #{sl['slice_index']}) in your QC Workbench.",
                    category="qc_assigned",
                    request_id=request_id,
                )
        conn.commit()
        if not res.get("assigned"):
            raise HTTPException(status_code=400, detail=f"Could not split request: {res.get('reason')}")
        return {"success": True, **res}
    finally:
        conn.close()


@router.post("/admin/tasks/{task_id}/reassign")
def reassign_qc_task(
    task_id: int,
    req: ReassignTaskRequest,
    caller_email: str = Depends(get_current_qc_admin),
):
    """Reassigns a task slice (and all its pending cases) to another qc_advocate_user."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        cur = conn.cursor()
        cur.execute("SELECT * FROM qc_tasks WHERE id = ?;", (task_id,))
        task = cur.fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task slice not found.")

        cur.execute(
            "SELECT id, email, full_name, role FROM users WHERE id = ? AND role = 'qc_advocate_user' AND is_approved = 1;",
            (req.target_advocate_id,),
        )
        target_adv = cur.fetchone()
        if not target_adv:
            raise HTTPException(status_code=404, detail="Target QC Advocate User not found or inactive.")

        old_email = task["advocate_email"]
        new_email = target_adv["email"]
        new_name = target_adv["full_name"] or new_email.split("@")[0]

        cur.execute(
            """
            UPDATE qc_tasks
            SET advocate_user_id = ?, advocate_email = ?, advocate_name = ?,
                status = CASE WHEN status = 'submitted' THEN 'in_progress' ELSE status END
            WHERE id = ?;
            """,
            (target_adv["id"], new_email, new_name, task_id),
        )
        cur.execute(
            """
            UPDATE qc_case_items
            SET advocate_user_id = ?, advocate_email = ?
            WHERE qc_task_id = ? AND verdict = 'pending';
            """,
            (target_adv["id"], new_email, task_id),
        )
        log_qc_audit(
            conn,
            actor_email=caller_email,
            actor_role=caller.get("role") or "qc_advocate_admin",
            action="task_reassigned",
            qc_request_id=task["qc_request_id"],
            qc_task_id=task_id,
            details={"from": old_email, "to": new_email, "reason": req.reason or ""},
        )
        recalculate_request_progress(conn, task["qc_request_id"])
        cur.execute("SELECT request_code FROM qc_requests WHERE id = ?;", (task["qc_request_id"],))
        req_row = cur.fetchone()
        req_code = req_row["request_code"] if req_row else f"QC-{task['qc_request_id']}"
        _create_notification(
            conn,
            new_email,
            f"Task Reassigned to You: {req_code}",
            f"Slice #{task['slice_index']} ({task['assigned_count']} case(s)) has been allocated to your QC Workbench.",
            category="qc_assigned",
            request_id=task["qc_request_id"],
        )
        conn.commit()
        return {"success": True, "task_id": task_id, "new_advocate_email": new_email}
    finally:
        conn.close()


@router.post("/admin/tasks/{task_id}/rework")
def send_task_for_rework(
    task_id: int,
    req: ReworkTaskRequest,
    caller_email: str = Depends(get_current_qc_admin),
):
    """Sends a submitted slice back to the assigned advocate for corrections."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        cur = conn.cursor()
        cur.execute("SELECT * FROM qc_tasks WHERE id = ?;", (task_id,))
        task = cur.fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task slice not found.")

        cur.execute(
            "UPDATE qc_tasks SET status = 'rework_requested', rework_notes = ? WHERE id = ?;",
            (req.rework_notes.strip(), task_id),
        )
        cur.execute(
            "UPDATE qc_requests SET status = 'in_progress' WHERE id = ? AND status = 'pending_qa_review';",
            (task["qc_request_id"],),
        )
        log_qc_audit(
            conn,
            actor_email=caller_email,
            actor_role=caller.get("role") or "qc_advocate_admin",
            action="task_rework_requested",
            qc_request_id=task["qc_request_id"],
            qc_task_id=task_id,
            details={"notes": req.rework_notes.strip()},
        )
        cur.execute("SELECT request_code FROM qc_requests WHERE id = ?;", (task["qc_request_id"],))
        req_row = cur.fetchone()
        req_code = req_row["request_code"] if req_row else f"QC-{task['qc_request_id']}"
        _create_notification(
            conn,
            task["advocate_email"],
            f"Rework Requested: {req_code} (Slice #{task['slice_index']})",
            f"QC Head requested rework: {req.rework_notes.strip()}",
            category="qc_assigned",
            request_id=task["qc_request_id"],
        )
        conn.commit()
        return {"success": True, "task_id": task_id, "status": "rework_requested"}
    finally:
        conn.close()


@router.post("/admin/requests/{request_id}/approve-dispatch")
def approve_and_dispatch_report(
    request_id: int,
    req: ApproveDispatchRequest,
    caller_email: str = Depends(get_current_qc_admin),
):
    """
    Final QA Sign-Off by qc_advocate_admin (or super_admin):
    Validates all cases are verified, marks request as 'delivered', and emails the customer.
    """
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        cur = conn.cursor()
        cur.execute("SELECT * FROM qc_requests WHERE id = ?;", (request_id,))
        req_row = cur.fetchone()
        if not req_row:
            raise HTTPException(status_code=404, detail="QC request not found.")
        req_dict = dict(req_row)

        progress = recalculate_request_progress(conn, request_id)
        if progress["total_cases"] > 0 and progress["completed_cases"] < progress["total_cases"]:
            remaining = progress["total_cases"] - progress["completed_cases"]
            raise HTTPException(
                status_code=400,
                detail=f"Cannot dispatch yet: {remaining} case(s) are still pending advocate verification.",
            )

        report_token = secrets.token_urlsafe(24)
        cur.execute("UPDATE qc_tasks SET status = 'approved' WHERE qc_request_id = ?;", (request_id,))
        cur.execute(
            """
            UPDATE qc_requests
            SET status = 'delivered',
                assigned_admin_email = ?,
                admin_qa_notes = ?,
                verified_report_token = ?,
                completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP),
                delivered_at = CURRENT_TIMESTAMP
            WHERE id = ?;
            """,
            (caller_email, (req.admin_qa_notes or "").strip(), report_token, request_id),
        )

        # Fetch all verified case items (including full eCourts raw_case_json) + customer branding & phone
        cur.execute(
            """
            SELECT id, subject_name, cnr, case_number, court_name, state_name, district_name,
                   party_name, case_status, similarity_score, raw_case_json,
                   verdict, verification_basis, advocate_remarks, verified_by, verified_at
            FROM qc_case_items
            WHERE qc_request_id = ?
            ORDER BY
                CASE verdict
                    WHEN 'confirmed_match' THEN 1
                    WHEN 'inconclusive' THEN 2
                    WHEN 'false_positive' THEN 3
                    ELSE 4
                END,
                id ASC;
            """,
            (request_id,),
        )
        verified_items = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT phone FROM users WHERE LOWER(email) = LOWER(?);", (req_dict["customer_email"],))
        cust_phone_row = cur.fetchone()
        customer_phone = cust_phone_row["phone"] if cust_phone_row else None

        customer_branding = None
        try:
            from app.routers.branding import get_effective_branding_for_email
            customer_branding = get_effective_branding_for_email(req_dict["customer_email"], include_data_urls=False)
        except Exception:
            customer_branding = None

        pdf_bytes = None
        pw_info = None
        pdf_filename = f"WatchDogAI_Verified_Dossier_{req_dict['request_code']}.pdf"
        try:
            raw_pdf = generate_qc_verified_report_pdf(
                req_dict=req_dict,
                items=verified_items,
                progress=progress,
                admin_qa_notes=(req.admin_qa_notes or "").strip(),
                approved_by=caller.get("full_name") or caller_email,
                branding=customer_branding,
            )
            # Encrypt with AES-256 using Watch Dog AI's official e-Aadhaar-style PDF protection
            from app.core.security import build_report_pdf_password, encrypt_pdf_bytes_aes256
            pw_info = build_report_pdf_password(
                email=req_dict["customer_email"],
                phone=customer_phone,
                report_id=req_dict["request_code"],
            )
            pdf_bytes = encrypt_pdf_bytes_aes256(raw_pdf, pw_info["password"])
        except Exception as pdf_err:
            print(f"[QC-PDF ERROR] Failed to generate/protect verified report PDF for {req_dict['request_code']}: {pdf_err}")

        pw_notice_html = ""
        if pw_info:
            pw_notice_html = """
                <div style="margin-top:12px;padding:12px 14px;background:#eff6ff;border:1px solid #93c5fd;border-radius:8px;color:#1e3a8a;font-size:13px;">
                    <strong>Password-Protected PDF:</strong> To open the attached report, enter the <strong>first 4 letters of your registered Email (UPPERCASE)</strong> followed by the <strong>last 4 digits of your registered Mobile Number</strong>.
                </div>
            """

        # Send verified report email to customer with the AES-256 protected Executive Dossier PDF attached
        mail_res = send_qc_notification_email(
            to_emails=[req_dict["customer_email"]],
            subject=f"[Verified Legal Dossier Attached] Watch Dog AI Legal QC — {req_dict['request_code']}",
            html_body=f"""
                <div style="font-family:Arial,sans-serif;max-width:640px;margin:auto;border:1px solid #e2e8f0;border-radius:10px;padding:24px;">
                    <h2 style="color:#059669;margin-top:0;">Legal Verification Complete — {req_dict['request_code']}</h2>
                    <p>Hello <strong>{req_dict.get('customer_name') or req_dict['customer_email']}</strong>,</p>
                    <p>Our Legal Advocate QC Team has completed cross-verifying the potential court record matches for <strong>{req_dict.get('search_query') or 'your batch search'}</strong>.</p>
                    <table style="width:100%;border-collapse:collapse;margin:16px 0;font-size:14px;">
                        <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Total Records Verified</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{progress['total_cases']}</td></tr>
                        <tr><td style="padding:8px;border:1px solid #e2e8f0;color:#dc2626;"><strong>Confirmed Matches</strong></td><td style="padding:8px;border:1px solid #e2e8f0;font-weight:700;">{progress['confirmed_count']}</td></tr>
                        <tr><td style="padding:8px;border:1px solid #e2e8f0;color:#059669;"><strong>False Positives (Ruled Out)</strong></td><td style="padding:8px;border:1px solid #e2e8f0;font-weight:700;">{progress['false_positive_count']}</td></tr>
                        <tr><td style="padding:8px;border:1px solid #e2e8f0;color:#d97706;"><strong>Inconclusive / Needs More Info</strong></td><td style="padding:8px;border:1px solid #e2e8f0;font-weight:700;">{progress['inconclusive_count']}</td></tr>
                    </table>
                    {f"<p><strong>Legal QC Head Notes:</strong> {req.admin_qa_notes}</p>" if req.admin_qa_notes else ""}
                    <p style="margin-top:16px;padding:12px 14px;background:#ecfdf5;border:1px solid #6ee7b7;border-radius:8px;color:#065f46;font-weight:700;">
                        Your complete QC-Verified Executive Legal Dossier PDF (<code>{pdf_filename}</code>) is attached directly to this email.
                    </p>
                    {pw_notice_html}
                </div>
            """,
            attachments=[(pdf_filename, pdf_bytes, "pdf")] if pdf_bytes else None,
        )
        cur.execute(
            "UPDATE qc_requests SET customer_mail_sent = ? WHERE id = ?;",
            (1 if mail_res.get("sent") else 0, request_id),
        )
        # Send in-app bell notification to the customer so they check their email for the attached PDF
        _create_notification(
            conn,
            req_dict["customer_email"],
            f"Verified Legal Report Sent — {req_dict['request_code']}",
            f"Our Legal Team verified {progress['total_cases']} record(s) for '{req_dict.get('search_query') or 'your search'}' ({progress['confirmed_count']} Confirmed, {progress['false_positive_count']} Ruled Out). Please check your email for the attached PDF report.",
            category="qc_delivered",
            request_id=request_id,
        )
        log_qc_audit(
            conn,
            actor_email=caller_email,
            actor_role=caller.get("role") or "qc_advocate_admin",
            action="report_approved_and_dispatched",
            qc_request_id=request_id,
            details={"customer_email": req_dict["customer_email"], "mail_sent": bool(mail_res.get("sent")), **progress},
        )
        conn.commit()
        return {
            "success": True,
            "request_id": request_id,
            "request_code": req_dict["request_code"],
            "status": "delivered",
            "customer_mail_sent": bool(mail_res.get("sent")),
            "summary": progress,
        }
    finally:
        conn.close()


@router.post("/admin/requests/{request_id}/resend-email")
def resend_delivered_qc_report(
    request_id: int,
    caller_email: str = Depends(get_current_qc_admin),
):
    """Re-generates and re-emails the AES-256 protected Verified Legal Dossier PDF for a delivered request."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        cur = conn.cursor()
        cur.execute("SELECT * FROM qc_requests WHERE id = ?;", (request_id,))
        req_row = cur.fetchone()
        if not req_row:
            raise HTTPException(status_code=404, detail="QC request not found.")
        req_dict = dict(req_row)
        if req_dict.get("status") != "delivered":
            raise HTTPException(status_code=400, detail="Only Verified & Delivered requests can be re-sent.")

        progress = recalculate_request_progress(conn, request_id)
        cur.execute(
            """
            SELECT id, subject_name, cnr, case_number, court_name, state_name, district_name,
                   party_name, case_status, similarity_score, raw_case_json,
                   verdict, verification_basis, advocate_remarks, verified_by, verified_at
            FROM qc_case_items
            WHERE qc_request_id = ?
            ORDER BY
                CASE verdict
                    WHEN 'confirmed_match' THEN 1
                    WHEN 'inconclusive' THEN 2
                    WHEN 'false_positive' THEN 3
                    ELSE 4
                END,
                id ASC;
            """,
            (request_id,),
        )
        verified_items = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT phone FROM users WHERE LOWER(email) = LOWER(?);", (req_dict["customer_email"],))
        cust_phone_row = cur.fetchone()
        customer_phone = cust_phone_row["phone"] if cust_phone_row else None

        customer_branding = None
        try:
            from app.routers.branding import get_effective_branding_for_email
            customer_branding = get_effective_branding_for_email(req_dict["customer_email"], include_data_urls=False)
        except Exception:
            customer_branding = None

        pdf_filename = f"WatchDogAI_Verified_Dossier_{req_dict['request_code']}.pdf"
        raw_pdf = generate_qc_verified_report_pdf(
            req_dict=req_dict,
            items=verified_items,
            progress=progress,
            admin_qa_notes=(req_dict.get("admin_qa_notes") or "").strip(),
            approved_by=req_dict.get("assigned_admin_email") or caller.get("full_name") or caller_email,
            branding=customer_branding,
        )
        from app.core.security import build_report_pdf_password, encrypt_pdf_bytes_aes256
        pw_info = build_report_pdf_password(
            email=req_dict["customer_email"],
            phone=customer_phone,
            report_id=req_dict["request_code"],
        )
        pdf_bytes = encrypt_pdf_bytes_aes256(raw_pdf, pw_info["password"])

        mail_res = send_qc_notification_email(
            to_emails=[req_dict["customer_email"]],
            subject=f"[Re-sent Verified Legal Dossier] Watch Dog AI Legal QC — {req_dict['request_code']}",
            html_body=f"""
                <div style="font-family:Arial,sans-serif;max-width:640px;margin:auto;border:1px solid #e2e8f0;border-radius:10px;padding:24px;">
                    <h2 style="color:#1e3a8a;margin-top:0;">Verified Legal Dossier (Re-sent) — {req_dict['request_code']}</h2>
                    <p>Hello <strong>{req_dict.get('customer_name') or req_dict['customer_email']}</strong>,</p>
                    <p>As requested, please find attached your AES-256 protected QC-Verified Legal Dossier PDF (<code>{pdf_filename}</code>) for <strong>{req_dict.get('search_query') or 'your search'}</strong>.</p>
                    <div style="margin-top:12px;padding:12px 14px;background:#eff6ff;border:1px solid #93c5fd;border-radius:8px;color:#1e3a8a;font-size:13px;">
                        <strong>Password-Protected PDF:</strong> To open the attached report, enter the <strong>first 4 letters of your registered Email (UPPERCASE)</strong> followed by the <strong>last 4 digits of your registered Mobile Number</strong>.
                    </div>
                </div>
            """,
            attachments=[(pdf_filename, pdf_bytes, "pdf")],
        )
        log_qc_audit(
            conn,
            actor_email=caller_email,
            actor_role=caller.get("role") or "qc_advocate_admin",
            action="report_resent",
            qc_request_id=request_id,
            details={"customer_email": req_dict["customer_email"], "mail_sent": bool(mail_res.get("sent"))},
        )
        conn.commit()
        return {
            "success": True,
            "request_code": req_dict["request_code"],
            "customer_email": req_dict["customer_email"],
            "mail_sent": bool(mail_res.get("sent")),
        }
    finally:
        conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# 4. QC Advocate User — Workbench Endpoints
# ──────────────────────────────────────────────────────────────────────────────
@router.get("/workbench/tasks")
def get_my_advocate_tasks(caller_email: str = Depends(get_current_qc_advocate)):
    """Returns all task slices assigned to the logged-in qc_advocate_user (or all open slices for admins)."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        role = (caller.get("role") or "").lower()
        cur = conn.cursor()
        if role in ("super_admin", "qc_advocate_admin"):
            cur.execute(
                """
                SELECT t.*, r.request_code, r.search_query, r.state_name, r.district_name,
                       r.customer_name, r.customer_org_name, r.sla_due_at, r.clues_json, r.status AS request_status
                FROM qc_tasks t
                JOIN qc_requests r ON r.id = t.qc_request_id
                ORDER BY t.assigned_at DESC;
                """
            )
        else:
            cur.execute(
                """
                SELECT t.*, r.request_code, r.search_query, r.state_name, r.district_name,
                       r.customer_name, r.customer_org_name, r.sla_due_at, r.clues_json, r.status AS request_status
                FROM qc_tasks t
                JOIN qc_requests r ON r.id = t.qc_request_id
                WHERE LOWER(t.advocate_email) = LOWER(?)
                ORDER BY CASE t.status WHEN 'rework_requested' THEN 1 WHEN 'in_progress' THEN 2 WHEN 'assigned' THEN 3 ELSE 4 END,
                         t.assigned_at DESC;
                """,
                (caller_email,),
            )
        tasks = []
        for r in cur.fetchall():
            d = dict(r)
            try:
                d["clues"] = json.loads(d.get("clues_json") or "{}")
            except Exception:
                d["clues"] = {}
            tasks.append(d)
        return {"success": True, "tasks": tasks}
    finally:
        conn.close()


@router.get("/workbench/tasks/{task_id}/items")
def get_task_case_items(task_id: int, caller_email: str = Depends(get_current_qc_advocate)):
    """Returns all court case records inside a specific advocate task slice."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        role = (caller.get("role") or "").lower()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT t.*, r.request_code, r.search_query, r.state_name, r.district_name,
                   r.customer_name, r.customer_org_name, r.clues_json, r.sla_due_at
            FROM qc_tasks t
            JOIN qc_requests r ON r.id = t.qc_request_id
            WHERE t.id = ?;
            """,
            (task_id,),
        )
        task = cur.fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task slice not found.")
        task_dict = dict(task)
        if role == "qc_advocate_user" and (task_dict.get("advocate_email") or "").lower() != caller_email.lower():
            raise HTTPException(status_code=403, detail="This task slice is assigned to another advocate.")

        try:
            task_dict["clues"] = json.loads(task_dict.get("clues_json") or "{}")
        except Exception:
            task_dict["clues"] = {}

        cur.execute(
            """
            SELECT id, qc_request_id, qc_task_id, subject_name, cnr, case_number, court_name,
                   state_name, district_name, party_name, case_status, similarity_score,
                   verdict, verification_basis, advocate_remarks, verified_by, verified_at, raw_case_json
            FROM qc_case_items
            WHERE qc_task_id = ?
            ORDER BY subject_name ASC, id ASC;
            """,
            (task_id,),
        )
        items = []
        for r in cur.fetchall():
            d = dict(r)
            try:
                d["raw_case"] = json.loads(d.get("raw_case_json") or "{}")
            except Exception:
                d["raw_case"] = {}
            d.pop("raw_case_json", None)
            items.append(d)

        return {"success": True, "task": task_dict, "items": items}
    finally:
        conn.close()


@router.put("/workbench/items/{item_id}")
def update_case_item_verdict(
    item_id: int,
    req: UpdateCaseVerdictRequest,
    caller_email: str = Depends(get_current_qc_advocate),
):
    """Updates an individual case item's verification verdict and advocate remarks."""
    verdict = (req.verdict or "").strip().lower()
    if verdict not in ("pending", "confirmed_match", "false_positive", "inconclusive"):
        raise HTTPException(status_code=400, detail="Invalid verdict value.")

    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        role = (caller.get("role") or "").lower()
        cur = conn.cursor()
        cur.execute("SELECT id, qc_request_id, qc_task_id, advocate_email FROM qc_case_items WHERE id = ?;", (item_id,))
        item = cur.fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="Case item not found.")
        if role == "qc_advocate_user" and (item["advocate_email"] or "").lower() != caller_email.lower():
            raise HTTPException(status_code=403, detail="You are not assigned to this case item.")

        cur.execute(
            """
            UPDATE qc_case_items
            SET verdict = ?,
                verification_basis = ?,
                advocate_remarks = ?,
                verified_by = ?,
                verified_at = CASE WHEN ? = 'pending' THEN NULL ELSE CURRENT_TIMESTAMP END
            WHERE id = ?;
            """,
            (
                verdict,
                (req.verification_basis or "").strip() or None,
                (req.advocate_remarks or "").strip() or None,
                caller_email,
                verdict,
                item_id,
            ),
        )
        progress = recalculate_request_progress(conn, item["qc_request_id"])
        conn.commit()
        return {"success": True, "item_id": item_id, "verdict": verdict, "progress": progress}
    finally:
        conn.close()


@router.post("/workbench/tasks/{task_id}/bulk-verdict")
def bulk_update_task_items(
    task_id: int,
    req: BulkVerdictRequest,
    caller_email: str = Depends(get_current_qc_advocate),
):
    """Applies a verdict & remark to multiple selected case items in one click."""
    verdict = (req.verdict or "").strip().lower()
    if verdict not in ("pending", "confirmed_match", "false_positive", "inconclusive"):
        raise HTTPException(status_code=400, detail="Invalid verdict value.")
    if not req.item_ids:
        raise HTTPException(status_code=400, detail="No case items selected.")

    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        role = (caller.get("role") or "").lower()
        cur = conn.cursor()
        cur.execute("SELECT id, qc_request_id, advocate_email FROM qc_tasks WHERE id = ?;", (task_id,))
        task = cur.fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task slice not found.")
        if role == "qc_advocate_user" and (task["advocate_email"] or "").lower() != caller_email.lower():
            raise HTTPException(status_code=403, detail="This task slice is assigned to another advocate.")

        placeholders = ",".join("?" for _ in req.item_ids)
        cur.execute(
            f"""
            UPDATE qc_case_items
            SET verdict = ?,
                verification_basis = ?,
                advocate_remarks = ?,
                verified_by = ?,
                verified_at = CASE WHEN ? = 'pending' THEN NULL ELSE CURRENT_TIMESTAMP END
            WHERE qc_task_id = ? AND id IN ({placeholders});
            """,
            [
                verdict,
                (req.verification_basis or "").strip() or None,
                (req.advocate_remarks or "").strip() or None,
                caller_email,
                verdict,
                task_id,
                *req.item_ids,
            ],
        )
        updated_count = cur.rowcount
        progress = recalculate_request_progress(conn, task["qc_request_id"])
        conn.commit()
        return {"success": True, "updated_count": updated_count, "progress": progress}
    finally:
        conn.close()


@router.post("/workbench/tasks/{task_id}/submit")
def submit_advocate_task_slice(
    task_id: int,
    caller_email: str = Depends(get_current_qc_advocate),
):
    """Submits a completed advocate slice for qc_advocate_admin QA sign-off."""
    conn = get_sqlite_conn()
    try:
        caller = _get_user_row(conn, caller_email)
        role = (caller.get("role") or "").lower()
        cur = conn.cursor()
        cur.execute("SELECT * FROM qc_tasks WHERE id = ?;", (task_id,))
        task = cur.fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task slice not found.")
        if role == "qc_advocate_user" and (task["advocate_email"] or "").lower() != caller_email.lower():
            raise HTTPException(status_code=403, detail="This task slice is assigned to another advocate.")

        cur.execute(
            "SELECT COUNT(*) AS cnt FROM qc_case_items WHERE qc_task_id = ? AND verdict = 'pending';",
            (task_id,),
        )
        pending_cnt = int(cur.fetchone()["cnt"] or 0)
        if pending_cnt > 0:
            raise HTTPException(
                status_code=400,
                detail=f"Please verify all cases before submitting ({pending_cnt} case(s) still pending).",
            )

        cur.execute(
            "UPDATE qc_tasks SET status = 'submitted', submitted_at = CURRENT_TIMESTAMP, rework_notes = NULL WHERE id = ?;",
            (task_id,),
        )
        progress = recalculate_request_progress(conn, task["qc_request_id"])
        log_qc_audit(
            conn,
            actor_email=caller_email,
            actor_role=role,
            action="task_slice_submitted",
            qc_request_id=task["qc_request_id"],
            qc_task_id=task_id,
            details={"progress": progress},
        )

        # If all slices are now complete -> notify qc_advocate_admin for Final QA Sign-Off
        if progress.get("status") == "pending_qa_review":
            cur.execute("SELECT request_code, search_query FROM qc_requests WHERE id = ?;", (task["qc_request_id"],))
            req_meta = cur.fetchone()
            for adm_em in _get_qc_admin_emails(conn):
                _create_notification(
                    conn,
                    adm_em,
                    f"Ready for Final QA Sign-Off — {req_meta['request_code']}",
                    f"All {progress['total_cases']} case(s) for '{req_meta['search_query'] or 'Batch'}' have been verified and are ready to send to the customer.",
                    category="qc_ready",
                    request_id=task["qc_request_id"],
                )
            admin_rcpts = _service_mail_recipients(conn)
            send_qc_notification_email(
                to_emails=admin_rcpts,
                subject=f"[Ready for QA Sign-Off] {req_meta['request_code']} — All {progress['total_cases']} Cases Verified",
                html_body=f"""
                    <div style="font-family:Arial,sans-serif;max-width:600px;margin:auto;border:1px solid #e2e8f0;border-radius:10px;padding:20px;">
                        <h3 style="color:#059669;margin-top:0;">All Advocate Slices Completed</h3>
                        <p>Request <strong>{req_meta['request_code']}</strong> ({req_meta['search_query'] or 'Batch'}) has reached 100% advocate verification.</p>
                        <p>Confirmed: <strong>{progress['confirmed_count']}</strong> | False Positives: <strong>{progress['false_positive_count']}</strong> | Inconclusive: <strong>{progress['inconclusive_count']}</strong></p>
                        <p>Please open the <strong>Legal QC Admin Dashboard</strong> to approve and dispatch the verified report to the customer.</p>
                    </div>
                """,
            )

        conn.commit()
        return {"success": True, "task_id": task_id, "status": "submitted", "request_progress": progress}
    finally:
        conn.close()

