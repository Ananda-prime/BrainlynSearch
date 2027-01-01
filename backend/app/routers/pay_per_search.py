"""Pay-per-search OTP authentication, paid reports, and PDF downloads."""

import io
import os
import re
import secrets
import time
import hmac as _hmac
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Depends, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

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
    """Generates and streams the unified Watch Dog AI Legal Case Analytics Report PDF for a paid Pay-Per-Search report."""
    rep = _get_paid_report_for_email(report_id, pps_user["email"])
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found or does not belong to your account.")

    from app.services.report_pdf_service import generate_official_analytics_report_pdf

    raw_pdf = generate_official_analytics_report_pdf(
        report_id=rep["report_id"],
        subject_name=str(rep.get("query_name") or "Legal Verification"),
        records=rep.get("records") or [],
        requested_by=pps_user["email"],
        organization="Pay-Per-Search Verified",
        jurisdiction="All India",
        auto_screen_quad=True,
        is_qc_verified=False,
        search_id=rep.get("search_id"),
    )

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


class UnifiedReportPdfRequest(BaseModel):
    report_id: Optional[str] = None
    search_id: Optional[str] = None
    subject_name: str = "Legal Verification"
    jurisdiction: Optional[str] = "All India"
    filename: Optional[str] = None
    records: List[Dict[str, Any]] = Field(default_factory=list)
    aml_matches: Optional[List[Dict[str, Any]]] = None
    mca_matches: Optional[List[Dict[str, Any]]] = None
    dt_defaulters: Optional[List[Dict[str, Any]]] = None
    dt_tribunals: Optional[List[Dict[str, Any]]] = None


@router.post("/api/reports/generate-pdf")
def generate_unified_report_pdf(req: UnifiedReportPdfRequest, request: Request):
    """
    Unified single-source PDF report generator for the Web Report Page (/report -> Save PDF).
    Produces the exact same pixel-identical Watch Dog AI Legal Case Analytics Report PDF
    used by Legal Advocate QC Email, Partner REST API, and Pay-Per-Search — encrypted with AES-256.
    """
    from app.core.security import decode_access_token, build_report_pdf_password, encrypt_pdf_bytes_aes256
    from app.core.state import get_sqlite_conn
    from app.services.report_pdf_service import generate_official_analytics_report_pdf

    auth_hdr = request.headers.get("authorization") or ""
    token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else (request.cookies.get("access_token") or "")
    payload = decode_access_token(token) if token else None
    if not payload or not payload.get("sub"):
        raise HTTPException(status_code=401, detail="Authentication required to generate report PDF.")

    user_email = str(payload.get("sub") or "").strip().lower()
    user_phone = str(payload.get("phone") or "").strip()
    user_name = user_email
    user_org = "Watch Dog AI"

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT full_name, phone, organization_name FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1;",
            (user_email,),
        )
        urow = cur.fetchone()
        if urow:
            if urow["full_name"]:
                user_name = f"{urow['full_name']} ({user_email})"
            if not user_phone and urow["phone"]:
                user_phone = str(urow["phone"]).strip()
            if urow["organization_name"]:
                user_org = str(urow["organization_name"]).strip()
        if not user_phone:
            cur.execute("SELECT phone FROM pps_users WHERE LOWER(email) = LOWER(?) LIMIT 1;", (user_email,))
            prow = cur.fetchone()
            if prow and prow["phone"]:
                user_phone = str(prow["phone"]).strip()
    except Exception:
        pass
    finally:
        conn.close()

    branding_cfg = None
    try:
        from app.routers.branding import get_effective_branding_for_email
        branding_cfg = get_effective_branding_for_email(user_email, include_data_urls=False)
    except Exception:
        pass

    rid = (req.report_id or "").strip() or f"RPT-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
    has_pre_quad = (
        req.aml_matches is not None
        and req.mca_matches is not None
        and req.dt_defaulters is not None
        and req.dt_tribunals is not None
    )

    raw_pdf = generate_official_analytics_report_pdf(
        report_id=rid,
        subject_name=req.subject_name or "Legal Verification",
        records=req.records or [],
        requested_by=user_name,
        organization=user_org,
        jurisdiction=req.jurisdiction or "All India",
        branding=branding_cfg,
        aml_matches=req.aml_matches,
        mca_matches=req.mca_matches,
        dt_defaulters=req.dt_defaulters,
        dt_tribunals=req.dt_tribunals,
        auto_screen_quad=not has_pre_quad,
        is_qc_verified=False,
        search_id=req.search_id,
    )

    pw_info = build_report_pdf_password(email=user_email, phone=user_phone, report_id=rid)
    protected_pdf = encrypt_pdf_bytes_aes256(raw_pdf, pw_info["password"])

    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", (req.filename or f"{rid}_WatchDogAI.pdf").strip())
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


