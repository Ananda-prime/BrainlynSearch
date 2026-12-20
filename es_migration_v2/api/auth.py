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
_auth_env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env")
load_dotenv(dotenv_path=_auth_env_path, override=False)
load_dotenv(override=False)

# JWT Configuration (SEC-002: Fail-fast if SECRET_KEY is missing or weak; never hardcode fallback)
SECRET_KEY = (os.getenv("SECRET_KEY") or "").strip()
if len(SECRET_KEY) < 32:
    raise RuntimeError(
        "FATAL SECURITY ERROR: SECRET_KEY environment variable must be set to at least 32 characters in .env."
    )
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "1440"))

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
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def decode_access_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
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
    
    # Always print OTP to stdout/console for local development/debugging
    print(f"\n==========================================")
    print(f"[OTP] GENERATED OTP FOR {email}: {otp}")
    print(f"==========================================\n")
    
    if not SMTP_HOST or not SMTP_USERNAME or not SMTP_PASSWORD:
        print("[WARNING] SMTP credentials not fully configured. Email not sent. Use the OTP from the console above.")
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
