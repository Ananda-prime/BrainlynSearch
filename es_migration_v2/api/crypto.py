"""
Watch Dog AI — Authenticated Field-Level PII Encryption (AES-256-GCM) & Blind Indexing (HMAC-SHA256).
SEC-011 Remediation:
  - Encrypts sensitive PII (buyer email, phone, PAN, DIN) before database persistence.
  - Uses unique 96-bit CSPRNG nonces per encryption (GCM authenticated tag detects any tampering).
  - Supports deterministic HMAC-SHA256 blind indexes for O(1) exact lookups on encrypted columns.
  - Backward-compatible: decrypt_pii() passes through legacy unencrypted values safely.
"""

import base64
import hashlib
import hmac
import os
import secrets
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dotenv import load_dotenv

_env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env")
load_dotenv(dotenv_path=_env_path, override=False)
load_dotenv(override=False)

_ENC_PREFIX = "enc:v1:"


def _derive_key(purpose: bytes) -> bytes:
    """
    Derives a 32-byte key using SHA-256 HMAC from PII_ENCRYPTION_KEY (preferred)
    or falls back to SECRET_KEY so encryption is always active once configured.
    """
    master = (os.getenv("PII_ENCRYPTION_KEY") or os.getenv("SECRET_KEY") or "").strip()
    if len(master) < 32:
        raise RuntimeError("PII_ENCRYPTION_KEY or SECRET_KEY (>=32 chars) must be set in .env.")
    return hmac.new(master.encode("utf-8"), purpose, hashlib.sha256).digest()


def encrypt_pii(plaintext: Optional[str]) -> str:
    """Encrypts a UTF-8 string with AES-256-GCM. Returns 'enc:v1:<base64(nonce + ciphertext + tag)>'."""
    if not plaintext:
        return ""
    s = str(plaintext)
    if s.startswith(_ENC_PREFIX):
        return s  # Already encrypted
    key = _derive_key(b"watchdog-ai-aes256gcm-v1")
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, s.encode("utf-8"), None)
    return _ENC_PREFIX + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_pii(ciphertext: Optional[str]) -> str:
    """Decrypts an 'enc:v1:...' value; passes through legacy plaintext values cleanly."""
    if not ciphertext:
        return ""
    s = str(ciphertext)
    if not s.startswith(_ENC_PREFIX):
        return s
    raw = base64.urlsafe_b64decode(s[len(_ENC_PREFIX):].encode("ascii"))
    nonce, ct = raw[:12], raw[12:]
    key = _derive_key(b"watchdog-ai-aes256gcm-v1")
    return AESGCM(key).decrypt(nonce, ct, None).decode("utf-8")


def blind_index(value: Optional[str]) -> str:
    """Returns a deterministic 64-hex-char HMAC-SHA256 blind index for exact lookup without decrypting."""
    if not value:
        return ""
    norm = str(value).strip().lower().encode("utf-8")
    key = _derive_key(b"watchdog-ai-blind-index-v1")
    return hmac.new(key, norm, hashlib.sha256).hexdigest()

