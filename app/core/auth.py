"""
app/core/auth.py
----------------
Phone + OTP authentication and stateless HMAC-SHA256 bearer tokens.
Ensures each user can only access their own FIR drafts and reports.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import get_settings

settings = get_settings()
_bearer_scheme = HTTPBearer(auto_error=False)

# In-memory OTP store: phone -> (otp_code, expires_at_monotonic)
_otp_store: dict[str, tuple[str, float]] = {}
OTP_TTL_SECONDS = 300
TOKEN_TTL_SECONDS = 86400 * 7  # 7 days


def normalize_phone(phone: str) -> str:
    """Normalize phone numbers or user IDs cleanly."""
    cleaned = phone.replace("whatsapp:", "").strip()
    if any(ch.isalpha() for ch in cleaned):
        return cleaned.lower()
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) == 10:
        return f"+91{digits}"
    if digits:
        return f"+{digits}"
    return cleaned


def hash_password(password: str) -> str:
    """Hash a password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2 hash."""
    try:
        salt, expected_hex = stored_hash.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def generate_otp(phone: str) -> str:
    """Generate and store a 6-digit OTP for a phone number."""
    norm = normalize_phone(phone)
    code = f"{secrets.randbelow(900000) + 100000}"
    _otp_store[norm] = (code, time.monotonic() + OTP_TTL_SECONDS)
    return code


def verify_otp_code(phone: str, code: str) -> bool:
    """Verify and consume a 6-digit OTP."""
    norm = normalize_phone(phone)
    entry = _otp_store.get(norm)
    if not entry:
        return False
    expected, expires_at = entry
    if time.monotonic() > expires_at:
        _otp_store.pop(norm, None)
        return False
    if not hmac.compare_digest(expected, code.strip()):
        return False
    _otp_store.pop(norm, None)
    return True


def create_access_token(phone: str) -> str:
    """Create a signed HMAC-SHA256 bearer token for the authenticated phone."""
    norm = normalize_phone(phone)
    payload = {"sub": norm, "exp": int(time.time()) + TOKEN_TTL_SECONDS}
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(
        settings.app_secret_key.encode(),
        payload_b64.encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{sig}"


def decode_access_token(token: str) -> str:
    """Verify token signature & expiry; return normalized phone number."""
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = hmac.new(
            settings.app_secret_key.encode(),
            payload_b64.encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            raise ValueError("Invalid signature")
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("Token expired")
        sub = payload.get("sub")
        if not sub:
            raise ValueError("Missing subject")
        return str(sub)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session. Please log in again.",
        ) from exc


async def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    """Require a valid Bearer token and return the logged-in user's phone."""
    if not creds or not creds.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please log in with your phone and OTP.",
        )
    return decode_access_token(creds.credentials)


async def get_optional_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str | None:
    """Return logged-in phone if Bearer token is present and valid, else None."""
    if not creds or not creds.credentials:
        return None
    return decode_access_token(creds.credentials)
