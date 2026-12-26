"""Pay-per-search OTP authentication, paid reports, and PDF downloads."""

import io
import os
import re
import time
import hmac as _hmac
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Depends, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from app.core.state import (
    get_sqlite_conn,
    get_pps_user,
    _check_auth_rate_limit,
    _store_otp,
    _get_otp,
    _delete_otp,
    _PPS_OTP_META,
    _list_paid_reports_for_email,
    _get_paid_report_for_email,
    _delete_paid_reports_for_email,
    _set_auth_cookie,
)
from app.schemas.models import PayPerSearchSendOtpRequest, PayPerSearchVerifyOtpRequest
from app.services.geoip_service import extract_client_ip

router = APIRouter()


@router.post("/api/pay-per-search/send-otp")
def pps_send_otp(req: PayPerSearchSendOtpRequest, request: Request):
    """Sends a 6-digit OTP to Email and SMS (when configured in .env) for Pay-Per-Search landing page users."""
    _check_auth_rate_limit(request, "pps_send_otp", max_hits=5, window_sec=60.0)
    from app.core.security import generate_otp, send_otp_email_and_sms

    email_clean = (req.email or "").strip().lower()
    phone_digits = "".join(ch for ch in (req.phone or "") if ch.isdigit())

    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_clean):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if len(phone_digits) < 10 or len(phone_digits) > 15:
        raise HTTPException(status_code=400, detail="Please enter a valid 10-digit mobile number.")

    phone_norm = phone_digits[-10:]

    # Enforce uniqueness across Professional/Enterprise accounts and Pay-Per-Search Email <-> Mobile binding
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, role FROM users WHERE LOWER(email) = LOWER(?);", (email_clean,))
        pro_user = cur.fetchone()
        if pro_user:
            raise HTTPException(
                status_code=409,
                detail="This email is already registered as a Professional / Enterprise account. Please use 'Professional / Enterprise User? Log In Here' to sign in.",
            )

        cur.execute("SELECT email, phone FROM pps_users WHERE LOWER(email) = LOWER(?);", (email_clean,))
        pps_by_email = cur.fetchone()
        if pps_by_email and str(pps_by_email["phone"] or "")[-10:] != phone_norm:
            raise HTTPException(
                status_code=409,
                detail="This email or mobile number is already registered with another account. Please use your registered email and mobile number together.",
            )

        cur.execute("SELECT email, phone FROM pps_users WHERE phone = ?;", (phone_norm,))
        pps_by_phone = cur.fetchone()
        if pps_by_phone and str(pps_by_phone["email"] or "").strip().lower() != email_clean:
            raise HTTPException(
                status_code=409,
                detail="This email or mobile number is already registered with another account. Please use your registered email and mobile number together.",
            )
    finally:
        conn.close()

    otp = generate_otp()
    _store_otp(f"pps:{email_clean}", otp, ttl=300)
    _PPS_OTP_META[email_clean] = {"phone": phone_norm, "expires": time.time() + 300}

    delivery = send_otp_email_and_sms(email_clean, phone_digits, otp)
    if delivery.get("email_sent") and delivery.get("sms_sent"):
        msg = "OTP sent to your email and mobile number."
    elif delivery.get("sms_sent"):
        msg = "OTP sent to your mobile number."
    elif delivery.get("email_sent"):
        msg = "OTP sent to your email address."
    else:
        msg = "OTP generated (check email or server console in dev mode)."

    return {
        "status": "success",
        "email": email_clean,
        "phone": phone_digits,
        "email_sent": delivery.get("email_sent", False),
        "sms_sent": delivery.get("sms_sent", False),
        "message": msg,
    }


@router.post("/api/pay-per-search/verify-otp")
def pps_verify_otp(req: PayPerSearchVerifyOtpRequest, request: Request):
    """Verifies Pay-Per-Search OTP and issues a scoped JWT for landing page payments & My Reports."""
    _check_auth_rate_limit(request, "pps_verify_otp", max_hits=6, window_sec=60.0)
    from app.core.security import create_access_token
    from datetime import timedelta as _td

    email_clean = (req.email or "").strip().lower()
    phone_digits = "".join(ch for ch in (req.phone or "") if ch.isdigit())
    otp_clean = (req.otp or "").strip()

    otp_key = f"pps:{email_clean}"
    stored_otp = _get_otp(otp_key)
    if not stored_otp:
        raise HTTPException(status_code=400, detail="OTP has expired or was not requested. Please request a new OTP.")
    if not _hmac.compare_digest(str(stored_otp), otp_clean):
        from app.core.state import _record_otp_failure
        attempts = _record_otp_failure(otp_key, max_attempts=5)
        if attempts >= 5:
            raise HTTPException(status_code=429, detail="Too many incorrect OTP attempts. This code has been invalidated — please request a new OTP.")
        raise HTTPException(status_code=400, detail=f"Incorrect OTP ({5 - attempts} attempt(s) remaining).")

    from app.core.state import _clear_otp_failures
    _clear_otp_failures(otp_key)

    meta = _PPS_OTP_META.pop(email_clean, None) or {}
    verified_phone = (phone_digits[-10:] if len(phone_digits) >= 10 else "") or meta.get("phone", "")
    _delete_otp(f"pps:{email_clean}")

    # Persist verified Pay-Per-Search Email <-> Mobile binding
    if verified_phone:
        conn = get_sqlite_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO pps_users (email, phone, last_login_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(email) DO UPDATE SET last_login_at = CURRENT_TIMESTAMP;
                """,
                (email_clean, verified_phone),
            )
            conn.commit()
        except Exception as e:
            print(f"[PPSUsers] Persist warning: {e}")
        finally:
            conn.close()

    token = create_access_token(
        data={
            "sub": email_clean,
            "phone": verified_phone,
            "role": "pay_per_search",
            "scope": "pay_per_search",
        },
        expires_delta=_td(hours=24),
    )

    try:
        from app.core.logging import log_security_event
        log_security_event("pps_otp_verified", "INFO", actor=email_clean, detail=f"phone_tail={verified_phone[-4:]}")
    except Exception:
        pass

    resp = JSONResponse(content={
        "status": "success",
        "access_token": token,
        "token_type": "bearer",
        "email": email_clean,
        "phone": verified_phone,
    })
    _set_auth_cookie(resp, token, request)
    return resp


@router.get("/api/pay-per-search/me")
def pps_me(pps_user: dict = Depends(get_pps_user)):
    return {"authenticated": True, "email": pps_user["email"], "phone": pps_user["phone"]}


@router.get("/api/pay-per-search/my-reports")
def pps_my_reports(page: int = 1, page_size: int = 10, pps_user: dict = Depends(get_pps_user)):
    """Returns paginated list of paid verification reports belonging ONLY to the OTP-verified user."""
    res = _list_paid_reports_for_email(pps_user["email"], page=page, page_size=page_size)
    return {"success": True, "email": pps_user["email"], **res}


class DeletePaidReportsRequest(BaseModel):
    report_ids: List[str]


@router.post("/api/pay-per-search/reports/delete")
def pps_delete_reports(req: DeletePaidReportsRequest, pps_user: dict = Depends(get_pps_user)):
    clean_ids = [str(r).strip() for r in (req.report_ids or []) if str(r).strip()]
    if not clean_ids:
        raise HTTPException(status_code=400, detail="Please select at least one report to delete.")
    deleted_count = _delete_paid_reports_for_email(pps_user["email"], clean_ids)
    return {"success": True, "deleted_count": deleted_count}


@router.get("/api/pay-per-search/reports/{report_id}")
def pps_get_report(report_id: str, pps_user: dict = Depends(get_pps_user)):
    """Returns a single paid verification report if owned by the OTP-verified user."""
    rep = _get_paid_report_for_email(report_id, pps_user["email"])
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found or does not belong to your account.")
    return {"success": True, "report": rep}


@router.get("/api/pay-per-search/reports/{report_id}/pdf")
def pps_download_report_pdf(report_id: str, pps_user: dict = Depends(get_pps_user)):
    """Generates and streams a certified PDF for a paid Pay-Per-Search report."""
    rep = _get_paid_report_for_email(report_id, pps_user["email"])
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found or does not belong to your account.")

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    except ImportError:
        raise HTTPException(status_code=500, detail="PDF generator (reportlab) is not installed.")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("WDTitle", parent=styles["Heading1"], fontSize=16, textColor=colors.HexColor("#1e3a8a"), spaceAfter=4)
    sub_style = ParagraphStyle("WDSub", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#475569"), spaceAfter=10)
    h2_style = ParagraphStyle("WDH2", parent=styles["Heading2"], fontSize=12, textColor=colors.HexColor("#0f172a"), spaceBefore=12, spaceAfter=6)
    cell_style = ParagraphStyle("WDCell", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#1e293b"))

    story = []
    story.append(Paragraph("WATCH DOG AI — Certified Legal &amp; Litigation Verification Report", title_style))
    story.append(Paragraph(
        f"Report ID: <b>{rep['report_id']}</b> &nbsp;|&nbsp; Search ID: <b>{rep.get('search_id') or 'N/A'}</b> &nbsp;|&nbsp; Payment ID: <b>{rep.get('payment_id') or 'Verified'}</b> &nbsp;|&nbsp; Generated: {str(rep.get('created_at') or '')[:19].replace('T', ' ')} UTC",
        sub_style,
    ))
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#cbd5e1")))
    story.append(Spacer(1, 10))

    summary_data = [
        ["Searched Subject", str(rep.get("query_name") or "N/A"), "Search Type", str(rep.get("search_type") or "party").upper()],
        ["Total Cases Found", str(rep.get("cases_count", 0)), "Risk Rating", str(rep.get("risk_level") or "LOW").upper()],
        ["Verified Account", pps_user["email"], "Payment Status", "PAID & VERIFIED"],
    ]
    summary_tbl = Table(summary_data, colWidths=[105, 165, 95, 155])
    summary_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f1f5f9")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#f1f5f9")),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(summary_tbl)
    story.append(Paragraph("Matched Litigation &amp; Registry Records", h2_style))

    records = rep.get("records") or []
    if not records:
        story.append(Paragraph("No adverse court litigation records were matched for this query across screened registries.", styles["Normal"]))
    else:
        import html as _html
        rows = [["#", "Party / Subject", "CNR / Case No", "Type", "Court / Location", "Filing / Status"]]
        for idx, rec in enumerate(records[:100], start=1):
            party = _html.escape(str(rec.get("party_name") or rec.get("name") or rec.get("petitioner") or "N/A")[:80], quote=False)
            cnr = _html.escape(str(rec.get("cnr") or rec.get("case_number") or "N/A")[:30], quote=False)
            ctype = _html.escape(str(rec.get("case_type") or ("CRIMINAL" if rec.get("is_criminal") else "CIVIL"))[:20], quote=False)
            court = _html.escape((" / ".join(x for x in [str(rec.get("court_name") or ""), str(rec.get("district_name") or ""), str(rec.get("state_name") or "")] if x) or "Indian Court")[:90], quote=False)
            status_str = _html.escape(f"{rec.get('registration_date') or 'N/A'} | {rec.get('case_status') or rec.get('status') or 'Recorded'}"[:60], quote=False)
            rows.append([
                str(idx),
                Paragraph(party, cell_style),
                Paragraph(cnr, cell_style),
                Paragraph(ctype, cell_style),
                Paragraph(court, cell_style),
                Paragraph(status_str, cell_style),
            ])
        rec_tbl = Table(rows, colWidths=[22, 130, 95, 58, 125, 90], repeatRows=1)
        rec_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 8),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(rec_tbl)

    story.append(Spacer(1, 14))
    story.append(Paragraph(
        "This certified report was generated by Watch Dog AI (watchdogai.in) from official eCourts, MCA, and Global AML/PEP registries.",
        sub_style,
    ))
    doc.build(story)
    buf.seek(0)
    raw_pdf = buf.getvalue()

    from app.core.security import build_report_pdf_password, encrypt_pdf_bytes_aes256
    pw_info = build_report_pdf_password(
        email=pps_user["email"],
        phone=pps_user.get("phone"),
        report_id=rep["report_id"],
    )
    protected_pdf = encrypt_pdf_bytes_aes256(raw_pdf, pw_info["password"])

    safe_rid = re.sub(r"[^A-Za-z0-9_-]", "", rep["report_id"]) or "WatchDogAI_Report"
    return StreamingResponse(
        io.BytesIO(protected_pdf),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_rid}.pdf"',
            "X-PDF-Protected": "true",
            "X-PDF-Password-Mode": pw_info["mode"],
            "X-PDF-Password-Rule": pw_info["rule_text"],
            "X-PDF-Password-Hint": pw_info["masked_example"],
        },
    )


@router.post("/api/reports/protect-pdf")
async def protect_report_pdf(
    request: Request,
    file: UploadFile = File(...),
    filename: Optional[str] = Form(None),
    report_id: Optional[str] = Form(None),
):
    """
    Encrypts a generated Watch Dog AI executive report PDF with AES-256 password protection
    (e-Aadhaar style: First 4 letters of Email in UPPERCASE + Last 4 digits of Mobile Number).
    Works for both Portal users (users table) and Pay-Per-Search OTP users (pps_users table).
    """
    from app.core.security import decode_access_token, build_report_pdf_password, encrypt_pdf_bytes_aes256
    from app.core.state import get_sqlite_conn

    auth_hdr = request.headers.get("authorization") or ""
    token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else (request.cookies.get("access_token") or "")
    payload = decode_access_token(token) if token else None
    if not payload or not payload.get("sub"):
        raise HTTPException(status_code=401, detail="Authentication required to download protected report PDF.")

    user_email = str(payload.get("sub") or "").strip().lower()
    user_phone = str(payload.get("phone") or "").strip()

    if not user_phone:
        conn = get_sqlite_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT phone FROM pps_users WHERE LOWER(email) = LOWER(?) LIMIT 1;", (user_email,))
            row = cur.fetchone()
            if row and row["phone"]:
                user_phone = str(row["phone"]).strip()
            else:
                cur.execute("SELECT phone FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1;", (user_email,))
                urow = cur.fetchone()
                if urow and urow["phone"]:
                    user_phone = str(urow["phone"]).strip()
        except Exception:
            pass
        finally:
            conn.close()

    MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MB safety cap against OOM DoS
    raw_pdf = await file.read(MAX_PDF_BYTES + 1)
    if len(raw_pdf) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF file exceeds maximum allowed size (25 MB).")
    if not raw_pdf or not raw_pdf.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Invalid PDF payload.")

    pw_info = build_report_pdf_password(email=user_email, phone=user_phone, report_id=report_id)
    try:
        protected_pdf = encrypt_pdf_bytes_aes256(raw_pdf, pw_info["password"])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PDF encryption failed: {e}")

    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", (filename or file.filename or "WatchDogAI_Report.pdf").strip())
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"

    return StreamingResponse(
        io.BytesIO(protected_pdf),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "X-PDF-Protected": "true",
            "X-PDF-Password-Mode": pw_info["mode"],
            "X-PDF-Password-Rule": pw_info["rule_text"],
            "X-PDF-Password-Hint": pw_info["masked_example"],
        },
    )


