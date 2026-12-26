"""User authentication: signup, OTP verification, login, logout, and profile."""

import os
import re
import time
import uuid
import hmac as _hmac
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import JSONResponse as _JSONResponse
from fastapi.security import OAuth2PasswordRequestForm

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
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}")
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
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error during approval: {e}")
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
    
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT full_name, role, tenant_id, organization_name, password_hash, is_approved, subscription_status FROM users WHERE email = ?;",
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
    resp = _JSONResponse(content={"access_token": access_token, "token_type": "bearer"})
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
                   subscription_status, plan_tier, subscription_expires_at, monthly_search_quota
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

        return {"success": True, "user": user_dict}
    finally:
        conn.close()


