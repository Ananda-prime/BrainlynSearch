"""Razorpay payment orders, verification, subscriptions, pricing, and webhooks."""

import os
import re
import json
import time
import hmac as _hmac
import hashlib as _hashlib
import secrets as _secrets
import base64
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends, Request, BackgroundTasks
from fastapi.responses import JSONResponse as _JSONResponse

from app.core.config import IS_PROD_ENV
from app.core.state import (
    get_sqlite_conn,
    get_current_user,
    get_pps_user,
    _get_pricing_config,
    _activate_user_plan,
    _persist_payment_order_pg,
    _save_paid_report,
    _set_auth_cookie,
    _is_criminal_record_py,
    _check_public_preview_rate_limit,
    _PREVIEW_LOCK,
    _PREVIEW_STORE,
    _PREVIEW_TTL,
    _PAYMENT_ORDERS,
)
from app.routers.search import search_records
from app.schemas.models import (
    SearchRequest,
    CreatePaymentOrderRequest,
    VerifyPaymentRequest,
    CreatePlanOrderRequest,
    VerifyPlanPaymentRequest,
)
from app.services.geoip_service import extract_client_ip

router = APIRouter()


_DEV_SIM_SECRET = _secrets.token_hex(32)


def _is_dev_test_payment_enabled() -> bool:
    """Strictly dev-only simulated payment mode when Razorpay keys are not set."""
    if IS_PROD_ENV:
        return False
    enabled = (os.getenv("ENABLE_DEV_TEST_PAYMENT", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
    rzp_key = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    return enabled and (not rzp_key or not rzp_secret)


@router.post("/api/payments/create-order")
def create_razorpay_order(
    req: CreatePaymentOrderRequest,
    request: Request,
    pps_user: dict = Depends(get_pps_user),
):
    """
    Creates a server-side Razorpay Order (amount strictly enforced server-side from REPORT_PRICE_INR).
    Requires OTP-verified Pay-Per-Search session (pps_user).
    Returns 503 with code PAYMENT_GATEWAY_NOT_CONFIGURED if keys are not yet populated in .env.
    """
    from app.core.state import _check_auth_rate_limit, get_trusted_client_ip
    _check_auth_rate_limit(request, "payment_create_order", max_hits=10, window_sec=60.0)
    client_ip = get_trusted_client_ip(request)
    _check_public_preview_rate_limit(client_ip)

    email_clean = pps_user["email"]
    phone_clean = (pps_user.get("phone") or req.phone or "").strip()[:20]
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_clean):
        raise HTTPException(status_code=400, detail="Please verify a valid email address via OTP first.")
    if not req.disclaimer_accepted:
        raise HTTPException(
            status_code=400,
            detail="You must accept the Legal Disclaimer & User Responsibility notice before proceeding to payment.",
        )

    try:
        from app.core.logging import log_security_event
        log_security_event(
            "payment_disclaimer_accepted",
            "INFO",
            actor=email_clean,
            detail=f"ip={client_ip} preview={req.preview_token[:12]}",
        )
    except Exception:
        pass

    now = time.time()
    with _PREVIEW_LOCK:
        entry = _PREVIEW_STORE.get(req.preview_token)
    if not entry or (now - entry["created_at"] > _PREVIEW_TTL):
        raise HTTPException(status_code=404, detail="Verification preview expired. Please run the search again.")

    rzp_key = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    price_inr = int(os.getenv("REPORT_PRICE_INR", "299") or "299")
    amount_paise = max(100, price_inr * 100)

    if not rzp_key or not rzp_secret:
        if _is_dev_test_payment_enabled():
            order_id = f"order_dev_{_secrets.token_hex(8)}"
            payment_id = f"pay_dev_{_secrets.token_hex(8)}"
            dev_sig = _hmac.new(
                _DEV_SIM_SECRET.encode("utf-8"),
                f"{order_id}|{payment_id}".encode("utf-8"),
                _hashlib.sha256,
            ).hexdigest()
            with _PREVIEW_LOCK:
                _PAYMENT_ORDERS[order_id] = {
                    "preview_token": req.preview_token,
                    "email": email_clean,
                    "phone": phone_clean,
                    "amount_paise": amount_paise,
                    "status": "created",
                    "dev_simulated": True,
                    "created_at": now,
                }
            _persist_payment_order_pg(order_id, req.preview_token, email_clean, phone_clean, amount_paise, "created")
            return {
                "success": True,
                "dev_simulated": True,
                "key_id": "rzp_dev_simulated",
                "order_id": order_id,
                "payment_id": payment_id,
                "signature": dev_sig,
                "amount": amount_paise,
                "currency": "INR",
                "buyer_email": email_clean,
                "buyer_phone": phone_clean,
            }
        raise HTTPException(
            status_code=503,
            detail={
                "code": "PAYMENT_GATEWAY_NOT_CONFIGURED",
                "message": "Razorpay checkout is ready — add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to .env and restart the server to accept payments."
            }
        )

    import httpx as _httpx
    receipt_id = f"wdai_{_secrets.token_hex(6)}"
    try:
        r = _httpx.post(
            "https://api.razorpay.com/v1/orders",
            auth=(rzp_key, rzp_secret),
            json={
                "amount": amount_paise,
                "currency": "INR",
                "receipt": receipt_id,
                "notes": {
                    "preview_token": req.preview_token,
                    "buyer_email": email_clean,
                    "buyer_phone": phone_clean,
                    "search_type": entry["payload"].get("search_type", "party"),
                },
            },
            timeout=12.0,
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail=f"Payment gateway error: {r.text[:200]}")
        order_data = r.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Unable to reach Razorpay API: {e}")

    order_id = order_data.get("id")
    with _PREVIEW_LOCK:
        _PAYMENT_ORDERS[order_id] = {
            "preview_token": req.preview_token,
            "email": email_clean,
            "phone": phone_clean,
            "amount_paise": amount_paise,
            "status": "created",
            "created_at": now,
        }
    _persist_payment_order_pg(order_id, req.preview_token, email_clean, phone_clean, amount_paise, "created")

    return {
        "success": True,
        "key_id": rzp_key,
        "order_id": order_id,
        "amount": amount_paise,
        "currency": "INR",
        "buyer_email": email_clean,
        "buyer_phone": phone_clean,
    }


@router.post("/api/payments/verify")
def verify_razorpay_payment(
    req: VerifyPaymentRequest,
    pps_user: dict = Depends(get_pps_user),
):
    """
    Cryptographically verifies Razorpay HMAC-SHA256 payment signature server-side.
    Requires OTP-verified Pay-Per-Search session matching the order's buyer email.
    Only after verification succeeds are the full report records fetched, persisted to My Reports, and returned.
    """
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    is_dev_order = _is_dev_test_payment_enabled() and (req.razorpay_order_id or "").startswith("order_dev_")
    verify_secret = _DEV_SIM_SECRET if is_dev_order else rzp_secret
    if not verify_secret:
        raise HTTPException(status_code=503, detail="Payment gateway secret not configured.")

    expected_sig = _hmac.new(
        verify_secret.encode("utf-8"),
        f"{req.razorpay_order_id}|{req.razorpay_payment_id}".encode("utf-8"),
        _hashlib.sha256,
    ).hexdigest()

    if not _hmac.compare_digest(expected_sig, (req.razorpay_signature or "").strip()):
        raise HTTPException(status_code=400, detail="Payment signature verification failed.")

    with _PREVIEW_LOCK:
        order = _PAYMENT_ORDERS.get(req.razorpay_order_id)
        entry = _PREVIEW_STORE.get(req.preview_token)
        if not order or order.get("preview_token") != req.preview_token or not entry:
            raise HTTPException(status_code=404, detail="Order or preview session not found.")
        if order.get("email") != pps_user["email"]:
            raise HTTPException(status_code=403, detail="Payment order does not match your verified session.")
        if order.get("status") == "paid" and order.get("cached_response"):
            return order["cached_response"]
        order["status"] = "paid"
        order["payment_id"] = req.razorpay_payment_id
        order["paid_at"] = time.time()
    _persist_payment_order_pg(
        req.razorpay_order_id, req.preview_token, order["email"],
        order.get("phone", ""), order["amount_paise"], "paid", req.razorpay_payment_id
    )
    try:
        from app.core.logging import log_security_event
        log_security_event("payment_verified", "INFO", actor=order["email"], detail=f"order={req.razorpay_order_id} payment={req.razorpay_payment_id}")
    except Exception:
        pass

    # Fetch full unlocked court records for the verified paid search
    p = entry["payload"]
    court_req = SearchRequest(
        name=p.get("query") or "" if p.get("search_type") != "cnr" else "",
        cnr=(p.get("query") or "").upper() if p.get("search_type") == "cnr" else None,
        state=p.get("state") or None,
        district=p.get("district") or None,
        registration_date=p.get("year_filing") or None,
        court_type=p.get("court_type") or "all",
        page=1,
        size=50,
        petitioner=(p.get("party_type") == "petitioner"),
        respondent=(p.get("party_type") == "respondent"),
    )
    records = []
    try:
        res = search_records(
            req=court_req,
            background_tasks=BackgroundTasks(),
            current_user=order["email"],
            log_query_type="paid_report_unlock",
        )
        if isinstance(res, dict):
            records = list(res.get("data") or res.get("results") or [])
    except Exception as e:
        print(f"[PaymentVerify] Court fetch warning: {e}")

    query_name = p.get("query") or p.get("cin") or "Subject"
    search_type = p.get("search_type") or "party"

    # Also include Global AML / PEP / Sanctions / MyNeta hits in the paid report
    aml_has_high = False
    try:
        from app.services.opensanctions_service import screen_subject
        aml_res = screen_subject(name=query_name, country="in", min_score=0.80, size=20)
        for m in (aml_res.get("matches") or []):
            cats = [str(c).lower() for c in (m.get("categories") or [])]
            is_high_cat = any(c in ("sanctions", "crime", "debarment") for c in cats)
            if is_high_cat:
                aml_has_high = True
            cat_label = " / ".join(c.upper() for c in cats) if cats else "AML / PEP WATCHLIST"
            datasets_str = ", ".join((m.get("datasets") or [])[:3]) or "OpenSanctions / MyNeta Registry"
            ident_str = ", ".join(str(x) for x in (m.get("identifiers") or [])[:2])
            records.append({
                "party_name": m.get("name") or m.get("caption") or query_name,
                "cnr": ident_str or m.get("entity_id") or m.get("id") or "AML-PEP",
                "case_type": cat_label,
                "court_name": datasets_str,
                "district_name": ", ".join((m.get("countries") or [])[:2]),
                "state_name": "",
                "registration_date": str(m.get("last_seen") or "Active")[:10],
                "case_status": (m.get("sanctions_info") or f"Matched in {cat_label} Registry")[:180],
                "similarity": m.get("similarity_pct", 90.0),
                "is_criminal": is_high_cat,
            })
    except Exception as e:
        print(f"[PaymentVerify] AML/PEP fetch warning: {e}")

    # Also include MCA Corporate / Disqualified Directors / Defaulters hits in the paid report
    try:
        from app.services.mca_service import screen_mca
        mca_res = screen_mca(name=query_name, cin=p.get("cin") or None, min_score=0.80, size=20)
        for m in (mca_res.get("matches") or []):
            records.append({
                "party_name": m.get("entity_name") or m.get("company_name") or m.get("director_name") or m.get("name") or query_name,
                "cnr": m.get("cin") or m.get("din") or "MCA-REGISTRY",
                "case_type": m.get("category") or "MCA Corporate Record",
                "court_name": m.get("roc") or "Ministry of Corporate Affairs (MCA)",
                "district_name": m.get("state") or "",
                "state_name": m.get("state") or "",
                "registration_date": m.get("disqualification_period") or m.get("default_year") or "N/A",
                "case_status": m.get("status") or m.get("category") or "Flagged in MCA Registry",
                "similarity": m.get("similarity_pct", 90.0),
                "is_criminal": False,
            })
    except Exception as e:
        print(f"[PaymentVerify] MCA fetch warning: {e}")

    # Also include RBI Credit / Wilful Defaulters & Tribunal (NGT) hits in the paid report
    dt_has_defaulter = False
    try:
        from app.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
        dt_res = screen_defaulters_and_tribunals(name=query_name, cin=p.get("cin") or None, threshold=0.78, limit=20)
        for d in (dt_res.get("defaulters") or []):
            dt_has_defaulter = True
            records.append({
                "party_name": d.get("borrower_name") or query_name,
                "cnr": d.get("borrower_pan") or d.get("director_din") or d.get("reporting_cycle") or "RBI-DEFAULTER",
                "case_type": d.get("category_label") or "RBI Wilful Defaulter",
                "court_name": d.get("bank_name") or "RBI / Bank Registry",
                "district_name": d.get("branch_name") or "",
                "state_name": d.get("state") or "",
                "registration_date": d.get("reporting_cycle") or "N/A",
                "case_status": f"Outstanding: {d.get('outstanding_display', '—')}",
                "similarity": d.get("similarity_pct", 90.0),
                "is_criminal": True,
            })
        for t in (dt_res.get("tribunals") or []):
            records.append({
                "party_name": t.get("party_name") or query_name,
                "cnr": t.get("case_number") or t.get("diary_number") or "NGT",
                "case_type": t.get("tribunal_name") or "National Green Tribunal",
                "court_name": t.get("zonal_bench") or "NGT Bench",
                "district_name": t.get("location") or "",
                "state_name": "",
                "registration_date": t.get("filing_date") or "N/A",
                "case_status": t.get("case_status") or "Pending",
                "similarity": t.get("similarity_pct", 90.0),
                "is_criminal": False,
            })
    except Exception as e:
        print(f"[PaymentVerify] Defaulter/Tribunal fetch warning: {e}")

    has_crim = aml_has_high or dt_has_defaulter or any(r.get("is_criminal") or _is_criminal_record_py(r) for r in records)
    risk_level = "HIGH" if has_crim else ("MODERATE" if len(records) >= 3 else (entry.get("risk_level") or "LOW"))

    saved_report = _save_paid_report(
        order_id=req.razorpay_order_id,
        payment_id=req.razorpay_payment_id,
        email=order["email"],
        phone=order.get("phone", ""),
        query_name=query_name,
        search_type=search_type,
        risk_level=risk_level,
        counts=entry.get("counts") or {},
        records=records,
        search_id=entry.get("search_id"),
    )

    response_payload = {
        "success": True,
        "verified": True,
        "report_id": saved_report["report_id"],
        "search_id": saved_report["search_id"],
        "created_at": saved_report["created_at"],
        "risk_level": saved_report["risk_level"],
        "search_type": search_type,
        "payment_id": req.razorpay_payment_id,
        "order_id": req.razorpay_order_id,
        "query_name": query_name,
        "records": records,
        "counts": entry["counts"],
    }
    with _PREVIEW_LOCK:
        if req.razorpay_order_id in _PAYMENT_ORDERS:
            _PAYMENT_ORDERS[req.razorpay_order_id]["cached_response"] = response_payload
    return response_payload


@router.get("/api/pricing")
def get_public_pricing():
    """Returns public plan pricing and quotas configured via .env."""
    cfg = _get_pricing_config()
    return {
        "success": True,
        **cfg,
        "plans": {
            "pay_per_search": {
                "id": "pay_per_search",
                "name": "Pay Per Search",
                "price_inr": cfg["report_price_inr"],
                "billing": "one_time",
            },
            "professional": {
                "id": "professional",
                "name": "Professional",
                "price_inr": cfg["pro_price_inr"],
                "monthly_quota": cfg["pro_monthly_quota"],
                "duration_days": cfg["plan_duration_days"],
                "billing": "monthly_pass",
            },
            "enterprise": {
                "id": "enterprise",
                "name": "Enterprise",
                "price_inr": cfg["enterprise_price_inr"],
                "monthly_quota": cfg["enterprise_monthly_quota"],
                "duration_days": cfg["plan_duration_days"],
                "billing": "monthly_pass" if cfg["enterprise_price_inr"] > 0 else "custom",
            },
        },
    }



@router.post("/api/payments/plan/create-order")
def create_plan_razorpay_order(
    req: CreatePlanOrderRequest,
    current_user: str = Depends(get_current_user),
):
    """
    Creates a server-side Razorpay Order for upgrading a logged-in Free Trial account
    to Professional or Enterprise (amount strictly enforced server-side from .env).
    """
    plan = (req.plan or "").strip().lower()
    if plan not in ("pay_per_search", "professional", "enterprise"):
        raise HTTPException(status_code=400, detail="Invalid plan selected. Choose 'pay_per_search', 'professional', or 'enterprise'.")

    cfg = _get_pricing_config()
    if plan == "pay_per_search":
        price_inr = int(cfg.get("report_price_inr") or os.getenv("REPORT_PRICE_INR", "299") or 299)
    elif plan == "professional":
        price_inr = cfg["pro_price_inr"]
    else:
        price_inr = cfg["enterprise_price_inr"]
    if price_inr <= 0:
        raise HTTPException(
            status_code=400,
            detail="Enterprise pricing is set to Custom. Please contact sales@watchdog.ai or your account administrator."
        )

    rzp_key = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not rzp_key or not rzp_secret:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "PAYMENT_GATEWAY_NOT_CONFIGURED",
                "message": "Razorpay checkout is ready — add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to .env and restart the server to accept payments."
            }
        )

    amount_paise = max(100, int(price_inr) * 100)
    duration_days = cfg["plan_duration_days"]

    buyer_name = current_user.split("@")[0]
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT full_name FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        urow = cur.fetchone()
        if urow and urow["full_name"]:
            buyer_name = urow["full_name"]
    finally:
        conn.close()

    import httpx as _httpx
    receipt_id = f"wdai_{plan[:3]}_{_secrets.token_hex(5)}"
    try:
        r = _httpx.post(
            "https://api.razorpay.com/v1/orders",
            auth=(rzp_key, rzp_secret),
            json={
                "amount": amount_paise,
                "currency": "INR",
                "receipt": receipt_id,
                "notes": {
                    "order_type": "plan_upgrade",
                    "plan_tier": plan,
                    "user_email": current_user,
                    "duration_days": str(duration_days),
                },
            },
            timeout=12.0,
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail=f"Payment gateway error: {r.text[:200]}")
        order_data = r.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Unable to reach Razorpay API: {e}")

    order_id = order_data.get("id")
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT OR REPLACE INTO plan_payment_orders
                (order_id, user_email, plan_tier, amount_paise, currency, duration_days, status)
            VALUES (?, ?, ?, ?, 'INR', ?, 'created');
            """,
            (order_id, current_user.strip().lower(), plan, amount_paise, duration_days),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "success": True,
        "key_id": rzp_key,
        "order_id": order_id,
        "amount": amount_paise,
        "price_inr": price_inr,
        "currency": "INR",
        "plan": plan,
        "duration_days": duration_days,
        "buyer_email": current_user,
        "buyer_name": buyer_name,
    }



@router.post("/api/payments/plan/verify")
def verify_plan_razorpay_payment(
    req: VerifyPlanPaymentRequest,
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """
    Verifies Razorpay HMAC-SHA256 payment signature for a Professional/Enterprise upgrade
    and immediately activates the user's plan and monthly quota.
    """
    rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    is_dev_order = _is_dev_test_payment_enabled() and (req.razorpay_order_id or "").startswith("order_dev_")
    verify_secret = _DEV_SIM_SECRET if is_dev_order else rzp_secret
    if not verify_secret:
        raise HTTPException(status_code=503, detail="Payment gateway secret not configured.")

    expected_sig = _hmac.new(
        verify_secret.encode("utf-8"),
        f"{req.razorpay_order_id}|{req.razorpay_payment_id}".encode("utf-8"),
        _hashlib.sha256,
    ).hexdigest()
    if not _hmac.compare_digest(expected_sig, (req.razorpay_signature or "").strip()):
        raise HTTPException(status_code=400, detail="Payment signature verification failed.")

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT order_id, user_email, plan_tier, amount_paise, duration_days, status FROM plan_payment_orders WHERE order_id = ?;",
            (req.razorpay_order_id,),
        )
        order = cur.fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Plan upgrade order not found.")
        if (order["user_email"] or "").lower() != current_user.strip().lower():
            raise HTTPException(status_code=403, detail="Payment order does not belong to your account.")

        already_paid = (order["status"] == "paid")
        if not already_paid:
            cur.execute(
                "UPDATE plan_payment_orders SET status = 'paid', payment_id = ?, paid_at = CURRENT_TIMESTAMP WHERE order_id = ?;",
                (req.razorpay_payment_id, req.razorpay_order_id),
            )
            conn.commit()
        plan_tier = order["plan_tier"]
        duration_days = order["duration_days"]
    finally:
        conn.close()

    activated = _activate_user_plan(current_user, plan_tier, duration_days=duration_days)
    try:
        from app.core.logging import log_security_event
        log_security_event(
            "plan_payment_verified",
            "INFO",
            actor=current_user,
            detail=f"plan={plan_tier} order={req.razorpay_order_id} payment={req.razorpay_payment_id}",
        )
    except Exception:
        pass

    from app.core.security import create_access_token
    new_token = create_access_token(data={
        "sub": activated["email"],
        "name": activated["full_name"],
        "role": activated["role"],
        "tenant_id": activated["tenant_id"],
        "organization_name": activated["organization_name"],
        "subscription_status": activated["subscription_status"],
        "plan_tier": activated["plan_tier"],
    })

    resp = _JSONResponse(content={
        "success": True,
        "verified": True,
        "plan_tier": activated["plan_tier"],
        "subscription_status": activated["subscription_status"],
        "subscription_expires_at": activated["subscription_expires_at"],
        "monthly_search_quota": activated["monthly_search_quota"],
    })
    _set_auth_cookie(resp, new_token, request)
    return resp


@router.post("/api/payments/webhook")
async def razorpay_webhook(request: Request):
    """Server-to-server Razorpay webhook with HMAC-SHA256 signature validation."""
    webhook_secret = (os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip()
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Webhook secret not configured.")
    raw_body = await request.body()
    received_sig = (request.headers.get("X-Razorpay-Signature") or "").strip()
    expected_sig = _hmac.new(webhook_secret.encode("utf-8"), raw_body, _hashlib.sha256).hexdigest()
    if not _hmac.compare_digest(expected_sig, received_sig):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")
    try:
        event = json.loads(raw_body.decode("utf-8"))
        if event.get("event") in ("payment.captured", "order.paid"):
            pay_entity = (event.get("payload") or {}).get("payment", {}).get("entity", {})
            oid = pay_entity.get("order_id")
            pid = pay_entity.get("id")
            if oid:
                with _PREVIEW_LOCK:
                    if oid in _PAYMENT_ORDERS:
                        _PAYMENT_ORDERS[oid]["status"] = "paid"
                        _PAYMENT_ORDERS[oid]["payment_id"] = pid
                # Also check if this order is a Professional / Enterprise plan upgrade
                conn = get_sqlite_conn()
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT user_email, plan_tier, duration_days, status FROM plan_payment_orders WHERE order_id = ?;",
                        (oid,),
                    )
                    p_order = cur.fetchone()
                    if p_order and p_order["status"] != "paid":
                        cur.execute(
                            "UPDATE plan_payment_orders SET status = 'paid', payment_id = ?, paid_at = CURRENT_TIMESTAMP WHERE order_id = ?;",
                            (pid, oid),
                        )
                        conn.commit()
                        _activate_user_plan(p_order["user_email"], p_order["plan_tier"], duration_days=p_order["duration_days"])
                finally:
                    conn.close()
    except Exception:
        pass
    return {"status": "ok"}


