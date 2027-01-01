"""User authentication: signup, OTP verification, login, logout, and profile."""

import os
import re
import threading
import time
import uuid
import hmac as _hmac
from datetime import datetime
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import JSONResponse as _JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel

from app.core.state import (
    SQLITE_DB_PATH,
    get_sqlite_conn,
    get_current_user,
    _get_redis,
    _store_otp,
    _get_otp,
    _delete_otp,
    _set_auth_cookie,
    _check_auth_rate_limit,
    _PREVIEW_LOCK,
    _is_subscription_expired,
    _get_pricing_config,
    _get_monthly_search_usage,
)
from app.schemas.models import UserSignup, VerifyOtpRequest, ResendOtpRequest
from app.services.geoip_service import (
    extract_client_ip,
    record_access_event_async,
)

router = APIRouter()

# ── Per-Email Credential-Stuffing Lockout (8 failed logins -> 15 min cooldown) ──
_LOGIN_LOCK_MAX_FAILS = 8
_LOGIN_LOCK_WINDOW_SEC = 900  # 15 minutes
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAIL_MEM: dict[str, list[float]] = {}


def _is_account_login_locked(email: str) -> bool:
    key = f"login_fail:{email}"
    rc = _get_redis()
    if rc is not None:
        try:
            val = rc.get(key)
            if val is not None and int(val) >= _LOGIN_LOCK_MAX_FAILS:
                return True
        except Exception:
            pass
    now = time.time()
    with _LOGIN_FAIL_LOCK:
        ts_list = [t for t in _LOGIN_FAIL_MEM.get(key, []) if (now - t) < _LOGIN_LOCK_WINDOW_SEC]
        _LOGIN_FAIL_MEM[key] = ts_list
        return len(ts_list) >= _LOGIN_LOCK_MAX_FAILS


def _record_login_failure(email: str) -> int:
    key = f"login_fail:{email}"
    rc = _get_redis()
    if rc is not None:
        try:
            cnt = rc.incr(key)
            if cnt == 1:
                rc.expire(key, _LOGIN_LOCK_WINDOW_SEC)
            return int(cnt)
        except Exception:
            pass
    now = time.time()
    with _LOGIN_FAIL_LOCK:
        ts_list = [t for t in _LOGIN_FAIL_MEM.get(key, []) if (now - t) < _LOGIN_LOCK_WINDOW_SEC]
        ts_list.append(now)
        _LOGIN_FAIL_MEM[key] = ts_list
        return len(ts_list)


def _clear_login_failures(email: str) -> None:
    key = f"login_fail:{email}"
    rc = _get_redis()
    if rc is not None:
        try:
            rc.delete(key)
        except Exception:
            pass
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAIL_MEM.pop(key, None)

@router.post("/api/auth/logout")
def logout(request: Request):
    """Revokes the active JWT server-side and clears the HttpOnly access_token cookie."""
    from app.core.security import revoke_access_token

    raw_token = request.cookies.get("access_token")
    if not raw_token:
        auth_hdr = request.headers.get("authorization") or ""
        if auth_hdr.lower().startswith("bearer "):
            raw_token = auth_hdr[7:].strip()
    if raw_token:
        revoke_access_token(raw_token)

    resp = _JSONResponse(content={"success": True, "message": "Logged out successfully."})
    resp.delete_cookie(key="access_token", path="/", samesite="lax")
    return resp




@router.post("/api/auth/signup")
def signup(req: UserSignup, request: Request):
    _check_auth_rate_limit(request, "signup", max_hits=6, window_sec=60.0)
    pw = req.password or ""
    if (
        len(pw) < 8
        or not any(c.isupper() for c in pw)
        or not any(c.islower() for c in pw)
        or not any(c.isdigit() for c in pw)
    ):
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters and include an uppercase letter, a lowercase letter, and a number.",
        )
    from app.core.security import hash_password, generate_otp, send_otp_email
        
    email = req.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address format.")
        
    # Domain extraction
    domain = email.split("@")[-1]
    
    # Validation based on signup_type
    signup_type = req.signup_type
    org_name = req.org_name
    
    # Exclude public email domains for organization signups
    public_domains = {
        "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", 
        "live.com", "icloud.com", "aol.com", "zoho.com", "mail.com", "yandex.com", "rediffmail.com"
    }
    
    if signup_type in ("org_create", "org_join"):
        if domain in public_domains:
            raise HTTPException(
                status_code=400, 
                detail=f"Public email domains (like {domain}) cannot be used to register an organization. Please use a work email."
            )
            
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="An account with this email already exists.")
        cur.execute("SELECT id FROM pps_users WHERE LOWER(email) = LOWER(?);", (email,))
        if cur.fetchone():
            raise HTTPException(status_code=409, detail="This email is already registered as a Pay-Per-Search account. Please sign in via OTP on the landing page or use a different work email.")
            
        role = "law_professional"
        tenant_id = None
        organization_name = None
        organization_domain = None
        
        if signup_type == "org_create":
            if not org_name or not org_name.strip():
                raise HTTPException(status_code=400, detail="Organization Name is required to create an organization.")
            
            # Check if domain is already registered
            cur.execute("SELECT id FROM users WHERE organization_domain = ? LIMIT 1;", (domain,))
            if cur.fetchone():
                raise HTTPException(status_code=400, detail=f"An organization with the domain '{domain}' is already registered.")
            
            import uuid
            # Generate a unique 8-character tenant ID
            tenant_id = f"org_{uuid.uuid4().hex[:8]}"
            role = "org_admin"
            organization_name = org_name.strip()
            organization_domain = domain
            
        elif signup_type == "org_join":
            # Search for the org_admin of this domain to map tenant_id and org_name
            cur.execute(
                "SELECT tenant_id, organization_name FROM users WHERE organization_domain = ? AND role = 'org_admin' LIMIT 1;",
                (domain,)
            )
            org = cur.fetchone()
            if not org:
                raise HTTPException(
                    status_code=400,
                    detail=f"No organization is registered with the email domain '{domain}'. Please ask your administrator to create it first."
                )
            tenant_id = org["tenant_id"]
            organization_name = org["organization_name"]
            organization_domain = domain
            role = "org_user"
            
        pwd_hash = hash_password(req.password)
        clean_phone = "".join(ch for ch in (req.phone or "") if ch.isdigit()) or None
        cur.execute(
            """
            INSERT INTO users (email, password_hash, full_name, phone, is_approved, role, tenant_id, organization_name, organization_domain)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?);
            """,
            (email, pwd_hash, req.name, clean_phone, role, tenant_id, organization_name, organization_domain)
        )
        conn.commit()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Internal database error. Please try again later.")
    finally:
        conn.close()
        
    otp = generate_otp()
    _store_otp(email, otp, ttl=60)
        
    send_otp_email(email, otp)

    # Record signup IP & location asynchronously
    record_access_event_async(
        db_path=SQLITE_DB_PATH,
        event_type="signup",
        ip_address=extract_client_ip(request),
        user_email=email,
        visitor_id=request.cookies.get("wd_vid"),
        is_authenticated=True,
        user_agent=request.headers.get("user-agent"),
        path="/api/auth/signup",
        referrer=request.headers.get("referer"),
        redis_client=_get_redis(),
        update_user_signup=True,
    )
    return {"status": "success", "message": "Verification code sent to email."}

@router.post("/api/auth/verify-otp")
def verify_otp(req: VerifyOtpRequest, request: Request):
    _check_auth_rate_limit(request, "verify_otp", max_hits=6, window_sec=60.0)
    email = req.email.strip().lower()
    otp = req.otp.strip()
    
    stored_otp = _get_otp(email)
    if not stored_otp:
        raise HTTPException(status_code=400, detail="OTP has expired or does not exist. Please request a new code.")
        
    if not _hmac.compare_digest(str(stored_otp), str(otp)):
        from app.core.state import _record_otp_failure
        attempts = _record_otp_failure(email, max_attempts=5)
        if attempts >= 5:
            raise HTTPException(status_code=429, detail="Too many incorrect OTP attempts. This code has been invalidated — please request a new code.")
        raise HTTPException(status_code=400, detail=f"Incorrect verification code ({5 - attempts} attempt(s) remaining).")

    from app.core.state import _clear_otp_failures
    _clear_otp_failures(email)
        
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE users SET is_approved = 1 WHERE email = ?;", (email,))
        conn.commit()
        _delete_otp(email)
    except Exception:
        raise HTTPException(status_code=500, detail="Internal error during account verification. Please try again later.")
    finally:
        conn.close()
        
    return {"status": "success", "message": "Email verified and account activated."}

@router.post("/api/auth/resend-otp")
def resend_otp(req: ResendOtpRequest, request: Request):
    _check_auth_rate_limit(request, "resend_otp", max_hits=3, window_sec=60.0)
    from app.core.security import generate_otp, send_otp_email
        
    email = req.email.strip().lower()
    
    conn = get_sqlite_conn()
    user_exists = False
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE email = ?;", (email,))
        user_exists = cur.fetchone() is not None
    finally:
        conn.close()
        
    # SEC-006: Uniform response prevents account/email enumeration
    if user_exists:
        otp = generate_otp()
        _store_otp(email, otp, ttl=60)
        send_otp_email(email, otp)
    return {"status": "success", "message": "If an account exists for this email, a new verification code has been sent."}

@router.post("/api/auth/login")
def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends()):
    _check_auth_rate_limit(request, "login", max_hits=10, window_sec=60.0)
    from app.core.security import verify_password, create_access_token
        
    email = form_data.username.strip().lower()
    password = form_data.password

    if _is_account_login_locked(email):
        raise HTTPException(
            status_code=429,
            detail="Account temporarily locked due to too many failed login attempts. Please try again in 15 minutes.",
        )
    
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT full_name, role, tenant_id, organization_name, password_hash, is_approved, subscription_status, password_changed_at, created_at FROM users WHERE email = ?;",
            (email,)
        )
        user = cur.fetchone()
        client_ip = extract_client_ip(request)
        if not user:
            record_access_event_async(
                db_path=SQLITE_DB_PATH,
                event_type="login_failed",
                ip_address=client_ip,
                user_email=email,
                visitor_id=request.cookies.get("wd_vid"),
                is_authenticated=False,
                user_agent=request.headers.get("user-agent"),
                path="/api/auth/login",
                redis_client=_get_redis(),
            )
            raise HTTPException(status_code=400, detail="Invalid email or password.")
            
        if not verify_password(password, user["password_hash"]):
            _record_login_failure(email)
            record_access_event_async(
                db_path=SQLITE_DB_PATH,
                event_type="login_failed",
                ip_address=client_ip,
                user_email=email,
                visitor_id=request.cookies.get("wd_vid"),
                is_authenticated=False,
                user_agent=request.headers.get("user-agent"),
                path="/api/auth/login",
                redis_client=_get_redis(),
            )
            raise HTTPException(status_code=400, detail="Invalid email or password.")
            
        if not user["is_approved"]:
            raise HTTPException(status_code=403, detail="Your account registration is still pending verification.")

        _clear_login_failures(email)

        pw_policy = _compute_password_policy(user["password_changed_at"], user["created_at"])
        _ensure_password_expiry_notification(conn, email, pw_policy)
    finally:
        conn.close()
        
    access_token = create_access_token(data={
        "sub": email,
        "name": user["full_name"],
        "role": user["role"],
        "tenant_id": user["tenant_id"],
        "organization_name": user["organization_name"],
        "subscription_status": user["subscription_status"] or "unpurchased"
    })

    # Record successful login IP, location & check for new-country anomaly
    record_access_event_async(
        db_path=SQLITE_DB_PATH,
        event_type="login",
        ip_address=client_ip,
        user_email=email,
        visitor_id=request.cookies.get("wd_vid"),
        is_authenticated=True,
        user_agent=request.headers.get("user-agent"),
        path="/api/auth/login",
        referrer=request.headers.get("referer"),
        redis_client=_get_redis(),
        update_user_last_login=True,
        check_new_country=True,
    )
    resp = _JSONResponse(content={
        "access_token": access_token,
        "token_type": "bearer",
        "role": user["role"],
        **pw_policy,
    })
    _set_auth_cookie(resp, access_token, request)
    return resp

@router.get("/api/me")
@router.get("/api/auth/me")
def get_current_user_profile(current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, email, full_name, role, tenant_id, organization_name, organization_domain,
                   subscription_status, plan_tier, subscription_expires_at, monthly_search_quota,
                   password_changed_at, created_at
            FROM users WHERE LOWER(email) = LOWER(?);
            """,
            (current_user,)
        )
        user = cur.fetchone()
        if not user:
            # Support Pay-Per-Search (OTP) users opening /report so dashboard.html loads cleanly
            cur.execute("SELECT id, email, phone, created_at FROM pps_users WHERE LOWER(email) = LOWER(?);", (current_user,))
            pps_row = cur.fetchone()
            if pps_row:
                return {
                    "success": True,
                    "user": {
                        "id": -int(pps_row["id"]),
                        "email": pps_row["email"],
                        "full_name": pps_row["email"].split("@")[0],
                        "role": "pay_per_search",
                        "tenant_id": None,
                        "organization_name": "Pay-Per-Search",
                        "organization_domain": None,
                        "subscription_status": "purchased",
                        "plan_tier": "pay_per_search",
                        "monthly_search_quota": 0,
                        "monthly_searches_used": 0,
                        "monthly_searches_remaining": None,
                    },
                }
            raise HTTPException(status_code=404, detail="User profile not found.")
        
        user_dict = dict(user)
        role = (user_dict.get("role") or "law_professional").lower()
        sub_status = user_dict.get("subscription_status")
        if not sub_status:
            sub_status = "purchased" if role in ["super_admin", "org_admin", "org_user"] else "unpurchased"
        if role != "super_admin" and _is_subscription_expired(user_dict.get("subscription_expires_at")):
            sub_status = "unpurchased"
        user_dict["subscription_status"] = sub_status

        plan_tier = (user_dict.get("plan_tier") or "").strip().lower()
        if not plan_tier:
            if role in ("super_admin", "org_admin", "org_user"):
                plan_tier = "enterprise"
            elif sub_status in ("purchased", "subscribed"):
                plan_tier = "professional"
            else:
                plan_tier = "free"
        if sub_status not in ("purchased", "subscribed") and role not in ("super_admin", "org_admin", "org_user"):
            plan_tier = "free"
        user_dict["plan_tier"] = plan_tier

        cfg = _get_pricing_config()
        quota = user_dict.get("monthly_search_quota")
        if quota is None:
            quota = cfg["pro_monthly_quota"] if plan_tier == "professional" else (0 if plan_tier == "enterprise" else 0)
        used = _get_monthly_search_usage(current_user)
        user_dict["monthly_search_quota"] = int(quota or 0)
        user_dict["monthly_searches_used"] = used
        user_dict["monthly_searches_remaining"] = max(0, int(quota) - used) if (quota and int(quota) > 0) else None

        pw_policy = _compute_password_policy(user_dict.get("password_changed_at"), user_dict.get("created_at"))
        _ensure_password_expiry_notification(conn, user_dict["email"], pw_policy)
        user_dict.update(pw_policy)

        return {"success": True, "user": user_dict}
    finally:
        conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# Password Reset & 90-Day Password Rotation Policy (All Users)
# ──────────────────────────────────────────────────────────────────────────────
PASSWORD_MAX_AGE_DAYS = 90
PASSWORD_WARN_BEFORE_DAYS = 15


def _parse_iso_dt(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.replace("Z", "").split("+")[0], fmt)
        except Exception:
            continue
    return None


def _compute_password_policy(password_changed_at: Optional[str], created_at: Optional[str]) -> dict:
    ref_str = password_changed_at or created_at
    ref_dt = _parse_iso_dt(ref_str)
    if not ref_dt:
        return {
            "password_changed_at": ref_str,
            "password_age_days": 0,
            "password_days_remaining": PASSWORD_MAX_AGE_DAYS,
            "password_expired": False,
            "password_expiring_soon": False,
        }
    age_days = max(0, (datetime.utcnow() - ref_dt).days)
    remaining = max(0, PASSWORD_MAX_AGE_DAYS - age_days)
    return {
        "password_changed_at": ref_str,
        "password_age_days": age_days,
        "password_days_remaining": remaining,
        "password_expired": age_days >= PASSWORD_MAX_AGE_DAYS,
        "password_expiring_soon": (PASSWORD_MAX_AGE_DAYS - PASSWORD_WARN_BEFORE_DAYS) <= age_days < PASSWORD_MAX_AGE_DAYS,
    }


def _ensure_password_expiry_notification(conn, email: str, policy: dict) -> None:
    if not email or (not policy.get("password_expired") and not policy.get("password_expiring_soon")):
        return
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id FROM user_notifications
            WHERE LOWER(user_email) = LOWER(?) AND category = 'password_expiry' AND is_read = 0
            LIMIT 1;
            """,
            (email,),
        )
        if cur.fetchone():
            return
        if policy.get("password_expired"):
            title = "Password Reset Required (90-Day Security Policy)"
            msg = f"Your password is {policy['password_age_days']} days old and has reached the 90-day security limit. Click here to reset your password now."
        else:
            title = f"Password Expiring in {policy['password_days_remaining']} Day(s)"
            msg = "For account security, passwords must be updated every 90 days. Click here to reset your password."
        cur.execute(
            """
            INSERT INTO user_notifications (user_email, title, message, category, request_id, is_read)
            VALUES (?, ?, ?, 'password_expiry', NULL, 0);
            """,
            (email.strip().lower(), title, msg),
        )
        conn.commit()
    except Exception:
        pass


def _validate_strong_password(pw: str) -> None:
    if len(pw or "") < 8 or not re.search(r"[A-Z]", pw) or not re.search(r"[a-z]", pw) or not re.search(r"\d", pw):
        raise HTTPException(
            status_code=400,
            detail="New password must be at least 8 characters and include an uppercase letter, a lowercase letter, and a number.",
        )


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordOtpRequest(BaseModel):
    email: str
    otp: str
    new_password: str


@router.post("/api/auth/change-password")
def change_password(req: ChangePasswordRequest, current_user: str = Depends(get_current_user)):
    """Allows any authenticated user to reset/change their password and refreshes the 90-day rotation timer."""
    from app.core.security import verify_password, hash_password

    _validate_strong_password(req.new_password)
    if req.current_password == req.new_password:
        raise HTTPException(status_code=400, detail="New password must be different from your current password.")

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, password_hash FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        user = cur.fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User account not found.")
        if not verify_password(req.current_password, user["password_hash"]):
            raise HTTPException(status_code=400, detail="Current password is incorrect.")

        new_hash = hash_password(req.new_password)
        cur.execute(
            "UPDATE users SET password_hash = ?, password_changed_at = CURRENT_TIMESTAMP WHERE id = ?;",
            (new_hash, user["id"]),
        )
        cur.execute(
            "UPDATE user_notifications SET is_read = 1 WHERE LOWER(user_email) = LOWER(?) AND category = 'password_expiry';",
            (current_user,),
        )
        conn.commit()
        return {
            "success": True,
            "message": "Password updated successfully. Your next 90-day rotation reminder is reset.",
            "password_days_remaining": PASSWORD_MAX_AGE_DAYS,
            "password_expired": False,
        }
    finally:
        conn.close()


@router.post("/api/auth/forgot-password")
def forgot_password(req: ForgotPasswordRequest, request: Request):
    """Sends a 6-digit password reset OTP to the user's registered email."""
    _check_auth_rate_limit(request, "forgot_password", max_hits=4, window_sec=60.0)
    from app.core.security import generate_otp, send_qc_notification_email

    email = (req.email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, full_name FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        user = cur.fetchone()
    finally:
        conn.close()

    if user:
        otp = generate_otp()
        _store_otp(f"pwreset:{email}", otp, ttl=600)
        send_qc_notification_email(
            to_emails=[email],
            subject="Watch Dog AI — Password Reset Verification Code",
            html_body=f"""
                <div style="font-family:Arial,sans-serif;max-width:520px;margin:auto;border:1px solid #e2e8f0;border-radius:12px;padding:24px;">
                    <h2 style="color:#1e3a8a;margin-top:0;">Password Reset Code</h2>
                    <p>Hello <strong>{user['full_name'] or email}</strong>,</p>
                    <p>Use the verification code below to reset your Watch Dog AI password. This code expires in <strong>10 minutes</strong>.</p>
                    <div style="font-size:28px;font-weight:800;letter-spacing:6px;text-align:center;padding:14px;margin:16px 0;background:#eff6ff;color:#1e3a8a;border-radius:10px;border:1px solid #bfdbfe;">{otp}</div>
                    <p style="font-size:12px;color:#64748b;">If you did not request a password reset, you can safely ignore this email.</p>
                </div>
            """,
        )

    return {
        "success": True,
        "message": "If an account exists for that email, a 6-digit password reset code has been sent.",
    }


@router.post("/api/auth/reset-password")
def reset_password_with_otp(req: ResetPasswordOtpRequest, request: Request):
    """Verifies the email OTP and updates the user's password + 90-day rotation timestamp."""
    _check_auth_rate_limit(request, "reset_password", max_hits=6, window_sec=60.0)
    from app.core.security import hash_password
    from app.core.state import _record_otp_failure, _clear_otp_failures

    email = (req.email or "").strip().lower()
    otp = (req.otp or "").strip()
    otp_key = f"pwreset:{email}"

    _validate_strong_password(req.new_password)

    stored_otp = _get_otp(otp_key)
    if not stored_otp:
        raise HTTPException(status_code=400, detail="Verification code expired or invalid. Please request a new code.")
    if not _hmac.compare_digest(str(stored_otp), str(otp)):
        attempts = _record_otp_failure(otp_key, max_attempts=5)
        if attempts >= 5:
            raise HTTPException(status_code=429, detail="Too many incorrect attempts. Please request a new reset code.")
        raise HTTPException(status_code=400, detail="Invalid verification code.")

    _clear_otp_failures(otp_key)
    _delete_otp(otp_key)

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?);", (email,))
        user = cur.fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="Account not found.")
        cur.execute(
            "UPDATE users SET password_hash = ?, password_changed_at = CURRENT_TIMESTAMP WHERE id = ?;",
            (hash_password(req.new_password), user["id"]),
        )
        cur.execute(
            "UPDATE user_notifications SET is_read = 1 WHERE LOWER(user_email) = LOWER(?) AND category = 'password_expiry';",
            (email,),
        )
        conn.commit()
        return {"success": True, "message": "Password reset successfully. You can now sign in with your new password."}
    finally:
        conn.close()


