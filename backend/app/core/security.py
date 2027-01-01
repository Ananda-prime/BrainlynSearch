import os
import secrets
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import bcrypt
from jose import jwt, JWTError
from datetime import datetime, timedelta
from typing import Optional
from dotenv import load_dotenv

# Ensure .env is loaded before reading SECRET_KEY
from app.core.config import ENV_PATH as _auth_env_path, IS_PROD_ENV as _IS_PROD_ENV
load_dotenv(dotenv_path=_auth_env_path, override=False)
load_dotenv(override=False)

# JWT Configuration (SEC-002: Fail-fast if SECRET_KEY is missing or weak; never hardcode fallback)
SECRET_KEY = (os.getenv("SECRET_KEY") or "").strip()
if len(SECRET_KEY) < 32:
    raise RuntimeError(
        "FATAL SECURITY ERROR: SECRET_KEY environment variable must be set to at least 32 characters in .env."
    )
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "480"))

# Server-side JWT revocation denylist (Redis with thread-safe in-memory fallback)
import threading as _threading
import time as _time
import uuid as _uuid

_REVOKED_JTIS_LOCK = _threading.Lock()
_REVOKED_JTIS_MEM: dict[str, float] = {}


def _get_revocation_redis():
    try:
        from app.core.cache import redis_client
        return redis_client
    except Exception:
        return None


def revoke_access_token(token: Optional[str]) -> bool:
    """Revokes a JWT server-side by its jti claim until its natural expiration."""
    if not token:
        return False
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return False
    jti = payload.get("jti")
    if not jti:
        return False
    exp = payload.get("exp")
    now = _time.time()
    ttl = max(60, int(exp - now)) if isinstance(exp, (int, float)) else ACCESS_TOKEN_EXPIRE_MINUTES * 60

    rc = _get_revocation_redis()
    if rc is not None:
        try:
            rc.setex(f"revoked_jti:{jti}", ttl, "1")
        except Exception:
            pass
    with _REVOKED_JTIS_LOCK:
        _REVOKED_JTIS_MEM[str(jti)] = now + ttl
        # Opportunistic cleanup of expired in-memory entries
        if len(_REVOKED_JTIS_MEM) > 5000:
            expired_keys = [k for k, v in _REVOKED_JTIS_MEM.items() if v <= now]
            for k in expired_keys:
                _REVOKED_JTIS_MEM.pop(k, None)
    return True


def _is_jti_revoked(jti: Optional[str]) -> bool:
    if not jti:
        return False
    now = _time.time()
    with _REVOKED_JTIS_LOCK:
        exp_ts = _REVOKED_JTIS_MEM.get(str(jti))
        if exp_ts is not None:
            if exp_ts > now:
                return True
            _REVOKED_JTIS_MEM.pop(str(jti), None)
    rc = _get_revocation_redis()
    if rc is not None:
        try:
            if rc.exists(f"revoked_jti:{jti}"):
                return True
        except Exception:
            pass
    return False

# SMTP Configuration
SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587")) if os.getenv("SMTP_PORT") else 587
SMTP_USERNAME = os.getenv("SMTP_USERNAME")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USERNAME or "no-reply@watchdog.ai")

def hash_password(password: str) -> str:
    # bcrypt expects bytes, so we encode string to bytes first
    password_bytes = password.encode('utf-8')
    # Generate salt and hash the password
    hashed_bytes = bcrypt.hashpw(password_bytes, bcrypt.gensalt())
    # Return as string (which is stored in SQLite)
    return hashed_bytes.decode('utf-8')

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        plain_bytes = plain_password.encode('utf-8')
        hashed_bytes = hashed_password.encode('utf-8')
        return bcrypt.checkpw(plain_bytes, hashed_bytes)
    except Exception:
        return False

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    now_utc = datetime.utcnow()
    if expires_delta:
        expire = now_utc + expires_delta
    else:
        expire = now_utc + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({
        "iat": now_utc,
        "exp": expire,
        "jti": to_encode.get("jti") or _uuid.uuid4().hex,
    })
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def decode_access_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if _is_jti_revoked(payload.get("jti")):
            return None
        return payload
    except JWTError:
        return None

def generate_otp() -> str:
    # SEC-010: Cryptographically secure PRNG for 6-digit OTP
    return f"{secrets.randbelow(1_000_000):06d}"

def send_otp_email(email: str, otp: str, purpose: str = "Watch Dog AI Verification", valid_minutes: int = 5) -> bool:
    """
    Sends the OTP verification code via email.
    If SMTP settings are not configured, prints the OTP to console for debugging.
    Returns True if delivered via SMTP, False if console fallback was used.
    """
    subject = f"{purpose} - One-Time Password (OTP)"
    body = f"""
    <html>
      <body style="font-family: Arial, sans-serif; background-color: #0d1117; color: #c9d1d9; padding: 20px; text-align: center;">
        <div style="max-width: 500px; margin: 0 auto; background-color: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 30px; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.5);">
          <h2 style="color: #ff8c00; margin-bottom: 20px;">{purpose}</h2>
          <p style="font-size: 16px; margin-bottom: 20px;">Use the following One-Time Password (OTP) to verify your identity. This code is valid for {valid_minutes} minute{'s' if valid_minutes != 1 else ''}.</p>
          <div style="font-size: 32px; font-weight: bold; letter-spacing: 5px; color: #ff8c00; background-color: #0d1117; border: 1px dashed #30363d; padding: 15px; border-radius: 8px; display: inline-block; margin-bottom: 20px;">
            {otp}
          </div>
          <p style="font-size: 12px; color: #8b949e; margin-top: 20px;">If you did not request this verification, please ignore this email.</p>
        </div>
      </body>
    </html>
    """
    
    # Print OTP to stdout ONLY in non-production environments (never leak OTPs in prod logs)
    if not _IS_PROD_ENV:
        print(f"\n==========================================")
        print(f"[OTP DEV] GENERATED OTP FOR {email}: {otp}")
        print(f"==========================================\n")
    
    if not SMTP_HOST or not SMTP_USERNAME or not SMTP_PASSWORD:
        if not _IS_PROD_ENV:
            print("[WARNING] SMTP credentials not fully configured. Email not sent. Use the OTP from the console above.")
        else:
            print("[ERROR] SMTP credentials not configured in production; OTP email could not be delivered.")
        return False
        
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = SMTP_FROM
        msg["To"] = email
        
        part = MIMEText(body, "html")
        msg.attach(part)
        
        # Connect and send
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT)
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.sendmail(SMTP_FROM, email, msg.as_string())
        server.quit()
        print(f"[SUCCESS] OTP successfully sent to email {email}")
        return True
    except Exception as e:
        print(f"[ERROR] Failed to send OTP email to {email}: {e}")
        return False


def send_sales_inquiry_email(
    ticket_id: str,
    plan: str,
    company_name: str,
    work_email: str,
    phone: str,
    industry: str,
    message: str,
    client_ip: str = "unknown",
) -> bool:
    """Sends a formatted Sales / Request Callback lead email to SALES_INQUIRY_EMAIL (or SMTP_FROM)."""
    import html as _html
    recipient = (os.getenv("SALES_INQUIRY_EMAIL") or SMTP_FROM or "").strip()
    if not recipient:
        print("[SalesEmail] No SALES_INQUIRY_EMAIL or SMTP_FROM configured.")
        return False

    plan_label = (plan or "Enterprise").strip().title()
    subject = f"[Watch Dog AI Sales Lead — {plan_label}] {company_name} ({ticket_id})"
    body = f"""
    <html>
      <body style="font-family: Arial, sans-serif; color: #0f172a; background: #f8fafc; padding: 20px;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden;">
          <div style="background: #1e3a8a; color: #ffffff; padding: 18px 24px;">
            <h2 style="margin: 0; font-size: 18px;">Watch Dog AI — New Sales Callback Request</h2>
            <p style="margin: 4px 0 0; font-size: 12px; color: #bfdbfe;">Ticket ID: {_html.escape(ticket_id)} &nbsp;|&nbsp; Plan: {_html.escape(plan_label)}</p>
          </div>
          <div style="padding: 20px 24px;">
            <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
              <tr><td style="padding: 8px 0; color: #64748b; width: 150px;"><strong>Company Name</strong></td><td style="padding: 8px 0;">{_html.escape(company_name)}</td></tr>
              <tr><td style="padding: 8px 0; color: #64748b;"><strong>Work Email</strong></td><td style="padding: 8px 0;"><a href="mailto:{_html.escape(work_email)}">{_html.escape(work_email)}</a></td></tr>
              <tr><td style="padding: 8px 0; color: #64748b;"><strong>Phone Number</strong></td><td style="padding: 8px 0;">+91 {_html.escape(phone)}</td></tr>
              <tr><td style="padding: 8px 0; color: #64748b;"><strong>Industry Type</strong></td><td style="padding: 8px 0;">{_html.escape(industry)}</td></tr>
              <tr><td style="padding: 8px 0; color: #64748b;"><strong>Selected Plan</strong></td><td style="padding: 8px 0;">{_html.escape(plan_label)}</td></tr>
              <tr><td style="padding: 8px 0; color: #64748b; vertical-align: top;"><strong>Requirements</strong></td><td style="padding: 8px 0; white-space: pre-wrap;">{_html.escape(message)}</td></tr>
              <tr><td style="padding: 8px 0; color: #64748b;"><strong>Client IP</strong></td><td style="padding: 8px 0; font-family: monospace; font-size: 12px;">{_html.escape(client_ip)}</td></tr>
            </table>
          </div>
        </div>
      </body>
    </html>
    """

    if not SMTP_HOST or not SMTP_USERNAME or not SMTP_PASSWORD:
        print(f"[SalesEmail DEV] Lead {ticket_id}: {company_name} | {work_email} | +91 {phone} | {industry} | {plan_label}")
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = SMTP_FROM
        msg["To"] = recipient
        msg["Reply-To"] = work_email
        msg.attach(MIMEText(body, "html"))

        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT)
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.sendmail(SMTP_FROM, recipient, msg.as_string())
        server.quit()
        print(f"[SalesEmail] Sent sales lead {ticket_id} to {recipient}")
        return True
    except Exception as e:
        print(f"[SalesEmail ERROR] Failed to send sales lead {ticket_id} to {recipient}: {e}")
        return False


def send_billing_invoice_email(
    recipient_email: str,
    invoice_no: str,
    date_generated: str,
    billing_period: str,
    organization_name: str,
    organization_domain: str,
    tenant_id: str,
    line_items: list,
    subtotal: str,
    tax_rate: float,
    tax_amount: str,
    total_amount: str,
) -> dict:
    """
    Sends an Executive SaaS Billing & Reconciliation Statement email to the client
    from billing@watchdogai.in (BILLING_EMAIL). Supports dedicated BILLING_SMTP_USERNAME /
    BILLING_SMTP_PASSWORD if configured, otherwise uses SMTP_USERNAME / SMTP_PASSWORD.
    """
    import html as _html

    billing_from = (os.getenv("BILLING_EMAIL") or "billing@watchdogai.in").strip()
    billing_smtp_user = (os.getenv("BILLING_SMTP_USERNAME") or "").strip()
    billing_smtp_pass = (os.getenv("BILLING_SMTP_PASSWORD") or "").strip()
    if billing_smtp_user and billing_smtp_pass:
        smtp_user, smtp_pass = billing_smtp_user, billing_smtp_pass
    else:
        smtp_user, smtp_pass = SMTP_USERNAME, SMTP_PASSWORD

    if not smtp_user or not smtp_pass:
        return {"sent": False, "error": "SMTP credentials are not configured in .env.", "sender": billing_from}

    rows_html = ""
    for item in (line_items or []):
        desc = _html.escape(str(item.get("description") or ""))
        vol = _html.escape(str(item.get("volume") or 0))
        rate = _html.escape(str(item.get("rate") or "$0.00"))
        amt = _html.escape(str(item.get("amount") or "$0.00"))
        rows_html += f"""
            <tr>
                <td style="padding:11px 14px;border-bottom:1px solid #e2e8f0;color:#0f172a;font-weight:500;">{desc}</td>
                <td style="padding:11px 14px;border-bottom:1px solid #e2e8f0;color:#1e40af;font-weight:700;text-align:center;">{vol}</td>
                <td style="padding:11px 14px;border-bottom:1px solid #e2e8f0;color:#475569;text-align:right;">{rate}</td>
                <td style="padding:11px 14px;border-bottom:1px solid #e2e8f0;color:#0f172a;font-weight:700;text-align:right;">{amt}</td>
            </tr>
        """

    esc_org = _html.escape(organization_name or "Valued Client")
    esc_dom = _html.escape(organization_domain or "N/A")
    esc_tid = _html.escape(tenant_id or "N/A")
    esc_inv = _html.escape(invoice_no or "INV-WATCHDOG")
    esc_date = _html.escape(date_generated or "")
    esc_period = _html.escape(billing_period or "All Time (Aggregated)")
    esc_sub = _html.escape(str(subtotal or "$0.00"))
    esc_tax = _html.escape(str(tax_amount or "$0.00"))
    esc_tot = _html.escape(str(total_amount or "$0.00"))

    body = f"""
    <html>
    <body style="margin:0;padding:24px;background:#f1f5f9;font-family:Arial,Helvetica,sans-serif;color:#0f172a;">
      <div style="max-width:680px;margin:0 auto;background:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #e2e8f0;box-shadow:0 10px 30px rgba(15,23,42,0.08);">
        <div style="background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 60%,#2563eb 100%);padding:24px 28px;color:#ffffff;">
          <div style="font-size:12px;letter-spacing:1.2px;text-transform:uppercase;color:#bfdbfe;font-weight:700;">Watch Dog AI • Billing &amp; Reconciliation</div>
          <h2 style="margin:6px 0 4px 0;font-size:21px;font-weight:800;color:#ffffff;">Executive SaaS Billing Statement</h2>
          <div style="font-size:13px;color:#dbeafe;">Invoice: <strong>{esc_inv}</strong> &nbsp;|&nbsp; Period: <strong>{esc_period}</strong></div>
        </div>
        <div style="padding:24px 28px;">
          <table style="width:100%;border-collapse:collapse;margin-bottom:20px;font-size:13px;">
            <tr>
              <td style="vertical-align:top;width:55%;">
                <div style="font-size:11px;font-weight:700;color:#64748b;text-transform:uppercase;margin-bottom:4px;">Billed To</div>
                <div style="font-size:16px;font-weight:700;color:#0f172a;">{esc_org}</div>
                <div style="color:#475569;margin-top:2px;">Domain: {esc_dom}</div>
                <div style="color:#475569;">Contact: {_html.escape(recipient_email)}</div>
              </td>
              <td style="vertical-align:top;text-align:right;">
                <div style="font-size:11px;font-weight:700;color:#64748b;text-transform:uppercase;margin-bottom:4px;">Account Metrics</div>
                <div style="font-weight:700;color:#1e40af;">Tenant ID: {esc_tid}</div>
                <div style="color:#475569;margin-top:2px;">Date: {esc_date}</div>
                <div style="color:#16a34a;font-weight:600;margin-top:2px;">Status: Reconciled / Audited</div>
              </td>
            </tr>
          </table>

          <table style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">
            <thead>
              <tr style="background:#f8fafc;">
                <th style="padding:10px 14px;text-align:left;font-size:11px;color:#475569;text-transform:uppercase;border-bottom:1px solid #e2e8f0;">Service Activity Description</th>
                <th style="padding:10px 14px;text-align:center;font-size:11px;color:#475569;text-transform:uppercase;border-bottom:1px solid #e2e8f0;">Audited Volume</th>
                <th style="padding:10px 14px;text-align:right;font-size:11px;color:#475569;text-transform:uppercase;border-bottom:1px solid #e2e8f0;">Unit Rate</th>
                <th style="padding:10px 14px;text-align:right;font-size:11px;color:#475569;text-transform:uppercase;border-bottom:1px solid #e2e8f0;">Total Amount</th>
              </tr>
            </thead>
            <tbody>
              {rows_html}
            </tbody>
          </table>

          <div style="margin-top:18px;margin-left:auto;max-width:290px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;font-size:13.5px;">
            <div style="display:flex;justify-content:space-between;margin-bottom:6px;color:#475569;"><span>Sub-Total:</span><strong>{esc_sub}</strong></div>
            <div style="display:flex;justify-content:space-between;margin-bottom:10px;color:#475569;"><span>Tax ({tax_rate}%):</span><strong>{esc_tax}</strong></div>
            <div style="display:flex;justify-content:space-between;padding-top:10px;border-top:1px solid #cbd5e1;font-size:16px;font-weight:800;color:#15803d;"><span>TOTAL CHARGE:</span><span>{esc_tot}</span></div>
          </div>

          <p style="margin-top:22px;font-size:12px;color:#64748b;line-height:1.5;">
            Every billable transaction is immutably recorded in the Watch Dog AI platform audit log with sub-second timestamping.
            For billing questions or GST invoice requests, reply directly to <a href="mailto:{_html.escape(billing_from)}" style="color:#1e40af;font-weight:600;">{_html.escape(billing_from)}</a>.
          </p>
        </div>
        <div style="background:#f8fafc;padding:14px 28px;border-top:1px solid #e2e8f0;font-size:11.5px;color:#64748b;text-align:center;">
          © 2026 Watch Dog AI • watchdogai.in • Automated Ledger Reconciliation
        </div>
      </div>
    </body>
    </html>
    """

    def _attempt_send(from_addr: str) -> None:
        msg = MIMEMultipart()
        msg["From"] = f"Watch Dog AI Billing <{from_addr}>"
        msg["To"] = recipient_email
        msg["Reply-To"] = billing_from
        msg["Subject"] = f"Watch Dog AI Billing Invoice ({invoice_no}) — {organization_name}"
        msg.attach(MIMEText(body, "html"))

        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15)
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.sendmail(from_addr, [recipient_email], msg.as_string())
        server.quit()

    try:
        _attempt_send(billing_from)
        print(f"[BillingEmail] Sent invoice {invoice_no} to {recipient_email} from {billing_from}")
        return {"sent": True, "sender": billing_from}
    except Exception as e1:
        # If Zoho rejects sender mismatch when BILLING_SMTP_PASSWORD is not set separately, fall back to SMTP_FROM with Reply-To: billing@watchdogai.in
        if SMTP_FROM and SMTP_FROM.lower() != billing_from.lower():
            try:
                _attempt_send(SMTP_FROM)
                print(f"[BillingEmail] Sent invoice {invoice_no} to {recipient_email} via {SMTP_FROM} (Reply-To: {billing_from})")
                return {"sent": True, "sender": f"{SMTP_FROM} (Reply-To: {billing_from})"}
            except Exception as e2:
                print(f"[BillingEmail ERROR] Fallback send failed: {e2}")
                return {"sent": False, "error": str(e2), "sender": billing_from}
        print(f"[BillingEmail ERROR] Failed to send invoice {invoice_no} to {recipient_email}: {e1}")
        return {"sent": False, "error": str(e1), "sender": billing_from}


def build_report_pdf_password(email: str, phone: Optional[str] = None, report_id: Optional[str] = None) -> dict:
    """
    Generates an e-Aadhaar-style 8-character PDF open password:
      - Primary: First 4 alphanumeric chars of user's email (UPPERCASE) + Last 4 digits of registered mobile.
        Example: anandavelan0@gmail.com + 8438380222 -> ANAN0222
      - Fallback (if legacy account has no mobile stored yet): First 4 chars of email (UPPERCASE)
        + Last 4 alphanumeric chars of Report ID (or current year YYYY).
    """
    import datetime as _dt
    import re as _re

    local_part = (email or "USER").split("@")[0]
    letters = _re.sub(r"[^A-Za-z0-9]", "", local_part).upper()
    prefix = (letters[:4] if len(letters) >= 4 else (letters + "XXXX")[:4])

    phone_digits = _re.sub(r"\D", "", str(phone or ""))
    if len(phone_digits) >= 4:
        suffix = phone_digits[-4:]
        rule_mode = "email_mobile"
        rule_text = "First 4 letters of your registered Email (UPPERCASE) + Last 4 digits of your Mobile Number"
        masked_example = f"{prefix}**** (e.g. {prefix} + last 4 digits of mobile ending in {suffix[-2:]})"
    else:
        rid_clean = _re.sub(r"[^A-Za-z0-9]", "", str(report_id or "")).upper()
        if len(rid_clean) >= 4:
            suffix = rid_clean[-4:]
            rule_mode = "email_report_id"
            rule_text = "First 4 letters of your registered Email (UPPERCASE) + Last 4 characters of the Report ID"
            masked_example = f"{prefix}**** (First 4 letters of email + last 4 characters of Report ID)"
        else:
            suffix = str(_dt.datetime.utcnow().year)
            rule_mode = "email_year"
            rule_text = "First 4 letters of your registered Email (UPPERCASE) + Current Year (YYYY)"
            masked_example = f"{prefix}{suffix}"

    return {
        "password": f"{prefix}{suffix}",
        "mode": rule_mode,
        "rule_text": rule_text,
        "masked_example": masked_example,
        "prefix": prefix,
    }


def encrypt_pdf_bytes_aes256(pdf_bytes: bytes, user_password: str) -> bytes:
    """
    Applies AES-256 password encryption to a PDF byte stream using PyMuPDF (e-Aadhaar standard).
    Requires user_password to open/view; locks editing/modification with a random owner password.
    """
    import secrets as _secrets
    import pymupdf

    owner_pw = _secrets.token_urlsafe(24)
    perms = int(
        pymupdf.PDF_PERM_ACCESSIBILITY
        | pymupdf.PDF_PERM_PRINT
    )
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        encrypted = doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw=owner_pw,
            user_pw=user_password,
            permissions=perms,
            deflate=True,
        )
        return encrypted
    finally:
        doc.close()


def _normalize_indian_phone(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    return digits


def send_otp_sms(phone: str, otp: str) -> dict:
    """
    Sends the OTP verification code via SMS using the provider configured in .env.
    Supported SMS_PROVIDER values: 'msg91', 'fast2sms', 'twilio', 'webhook'.
    Gracefully skips if SMS credentials are not yet populated in .env.
    """
    clean_digits = _normalize_indian_phone(phone)
    if not clean_digits or len(clean_digits) < 10:
        return {"sent": False, "provider": None, "reason": "invalid_phone"}

    provider = (os.getenv("SMS_PROVIDER") or "").strip().lower()
    api_key = (os.getenv("SMS_API_KEY") or "").strip()
    sender_id = (os.getenv("SMS_SENDER_ID") or "WTCHDG").strip()
    template_id = (os.getenv("SMS_TEMPLATE_ID") or "").strip()
    webhook_url = (os.getenv("SMS_WEBHOOK_URL") or "").strip()

    if not provider:
        print(f"[SMS-OTP] SMS_PROVIDER not configured in .env — skipping SMS to +{clean_digits} (OTP delivered via Email).")
        return {"sent": False, "provider": None, "reason": "not_configured"}

    sms_text = f"Your Watch Dog AI verification OTP is {otp}. Valid for 5 minutes. Do not share this code."

    try:
        import httpx

        if provider == "msg91":
            if not api_key or not template_id:
                print("[SMS-OTP] MSG91 requires SMS_API_KEY and SMS_TEMPLATE_ID in .env.")
                return {"sent": False, "provider": "msg91", "reason": "missing_credentials"}
            resp = httpx.post(
                "https://control.msg91.com/api/v5/otp",
                params={"template_id": template_id, "mobile": clean_digits, "otp": otp},
                headers={"authkey": api_key, "Content-Type": "application/json"},
                timeout=10.0,
            )
            ok = resp.status_code in (200, 201)
            print(f"[SMS-OTP] MSG91 status={resp.status_code} mobile=+{clean_digits}")
            return {"sent": ok, "provider": "msg91", "status_code": resp.status_code}

        if provider == "fast2sms":
            if not api_key:
                print("[SMS-OTP] Fast2SMS requires SMS_API_KEY in .env.")
                return {"sent": False, "provider": "fast2sms", "reason": "missing_credentials"}
            ten_digit = clean_digits[-10:]
            payload = {
                "route": "dlt" if template_id else "otp",
                "variables_values": otp,
                "numbers": ten_digit,
            }
            if template_id:
                payload["sender_id"] = sender_id
                payload["message"] = template_id
            resp = httpx.post(
                "https://www.fast2sms.com/dev/bulkV2",
                json=payload,
                headers={"authorization": api_key, "Content-Type": "application/json"},
                timeout=10.0,
            )
            ok = resp.status_code in (200, 201)
            print(f"[SMS-OTP] Fast2SMS status={resp.status_code} mobile={ten_digit}")
            return {"sent": ok, "provider": "fast2sms", "status_code": resp.status_code}

        if provider == "twilio":
            sid = (os.getenv("TWILIO_ACCOUNT_SID") or "").strip()
            auth_tok = (os.getenv("TWILIO_AUTH_TOKEN") or "").strip()
            from_num = (os.getenv("TWILIO_FROM_NUMBER") or "").strip()
            if not (sid and auth_tok and from_num):
                print("[SMS-OTP] Twilio requires TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_FROM_NUMBER in .env.")
                return {"sent": False, "provider": "twilio", "reason": "missing_credentials"}
            resp = httpx.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                auth=(sid, auth_tok),
                data={"From": from_num, "To": f"+{clean_digits}", "Body": sms_text},
                timeout=10.0,
            )
            ok = resp.status_code in (200, 201)
            print(f"[SMS-OTP] Twilio status={resp.status_code} mobile=+{clean_digits}")
            return {"sent": ok, "provider": "twilio", "status_code": resp.status_code}

        if provider == "webhook":
            if not webhook_url:
                print("[SMS-OTP] Webhook provider requires SMS_WEBHOOK_URL in .env.")
                return {"sent": False, "provider": "webhook", "reason": "missing_credentials"}
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            resp = httpx.post(
                webhook_url,
                json={"phone": f"+{clean_digits}", "otp": otp, "sender_id": sender_id, "template_id": template_id, "message": sms_text},
                headers=headers,
                timeout=10.0,
            )
            ok = resp.status_code in (200, 201, 202)
            print(f"[SMS-OTP] Webhook status={resp.status_code} mobile=+{clean_digits}")
            return {"sent": ok, "provider": "webhook", "status_code": resp.status_code}

        print(f"[SMS-OTP] Unknown SMS_PROVIDER='{provider}'. Supported: msg91, fast2sms, twilio, webhook.")
        return {"sent": False, "provider": provider, "reason": "unsupported_provider"}
    except Exception as e:
        print(f"[SMS-OTP] Delivery error ({provider}): {e}")
        return {"sent": False, "provider": provider, "reason": str(e)}


def send_otp_email_and_sms(email: str, phone: str, otp: str, purpose: str = "Watch Dog AI Pay-Per-Search Verification") -> dict:
    """Delivers OTP to both Email and SMS (falls back cleanly to Email when SMS is not configured)."""
    email_sent = send_otp_email(email, otp, purpose=purpose, valid_minutes=5)
    sms_res = send_otp_sms(phone, otp) if phone else {"sent": False, "reason": "no_phone"}
    channels = []
    if email_sent:
        channels.append("email")
    if sms_res.get("sent"):
        channels.append("sms")
    return {
        "email_sent": email_sent,
        "sms_sent": bool(sms_res.get("sent")),
        "sms_provider": sms_res.get("provider"),
        "channels": channels,
    }


def send_qc_notification_email(
    to_emails: list,
    subject: str,
    html_body: str,
    attachments: Optional[list] = None,
) -> dict:
    """
    Sends Legal QC Advocate workflow notifications via the configured service SMTP mailbox.
    Supports optional attachments as a list of (filename, bytes_data, mime_subtype) tuples.
    Falls back gracefully to structured console logging when SMTP is not configured in dev.
    """
    recipients = [str(e).strip() for e in (to_emails or []) if str(e or "").strip()]
    if not recipients:
        fallback_rcpt = (os.getenv("QC_SERVICE_EMAIL") or os.getenv("SALES_INQUIRY_EMAIL") or SMTP_FROM or "").strip()
        if fallback_rcpt:
            recipients = [fallback_rcpt]
    if not recipients:
        print(f"[QC-Email] No recipients configured for subject: {subject}")
        return {"sent": False, "recipients": [], "fallback": True}

    if not SMTP_HOST or not SMTP_USERNAME or not SMTP_PASSWORD:
        att_info = f" | Attachments={[a[0] for a in (attachments or [])]}" if attachments else ""
        print(f"[QC-Email DEV FALLBACK] To={recipients} | Subject={subject}{att_info}")
        return {"sent": False, "recipients": recipients, "fallback": True}

    try:
        from email.mime.application import MIMEApplication

        msg = MIMEMultipart()
        msg["From"] = f"Watch Dog AI Legal QC <{SMTP_FROM}>"
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject
        msg.attach(MIMEText(html_body, "html"))

        for att in (attachments or []):
            if not att or len(att) < 2:
                continue
            fname, raw_bytes = att[0], att[1]
            subtype = att[2] if len(att) > 2 else "pdf"
            part = MIMEApplication(raw_bytes, _subtype=subtype)
            part.add_header("Content-Disposition", "attachment", filename=fname)
            msg.attach(part)

        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.sendmail(SMTP_FROM, recipients, msg.as_string())
        server.quit()
        print(f"[QC-Email] Sent '{subject}' to {recipients} (attachments={len(attachments or [])})")
        return {"sent": True, "recipients": recipients, "fallback": False}
    except Exception as e:
        print(f"[QC-Email ERROR] Failed to send '{subject}' to {recipients}: {e}")
        return {"sent": False, "recipients": recipients, "error": str(e), "fallback": False}

