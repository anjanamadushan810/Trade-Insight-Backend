import base64
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from jose import JWTError, jwt

from app.core.config import get_settings

settings = get_settings()


def _derive_aes_key(raw_secret: str) -> bytes:
    """Derive a deterministic 256-bit AES key from AUTH_ENCRYPTION_KEY."""
    return hashlib.sha256(raw_secret.encode("utf-8")).digest()


def hash_fingerprint(raw: str) -> str:
    """Return a short non-reversible SHA-256 fingerprint safe for logs and pool keys."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def encrypt_secret(plaintext: str) -> str:
    """Encrypt sensitive Deriv tokens at rest using AES-256-GCM."""
    if not plaintext:
        return ""
    key = _derive_aes_key(settings.AUTH_ENCRYPTION_KEY)
    nonce = os.urandom(12)
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_secret(token: str) -> str:
    """Decrypt AES-256-GCM encrypted token and fail explicitly on tampering."""
    if not token:
        return ""
    key = _derive_aes_key(settings.AUTH_ENCRYPTION_KEY)
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        if len(raw) < 13:
            raise ValueError("Encrypted payload too short")
        nonce, ciphertext = raw[:12], raw[12:]
        aesgcm = AESGCM(key)
        return aesgcm.decrypt(nonce, ciphertext, None).decode("utf-8")
    except (ValueError, InvalidTag, UnicodeDecodeError) as exc:
        raise ValueError("Decryption failed: invalid or tampered secret") from exc


def create_jwt_token(
    subject: str,
    token_type: str = "access",
    extra_claims: Optional[Dict[str, Any]] = None,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """Create a signed Trade Insight JWT token with issuer and unique jti."""
    now = datetime.now(timezone.utc)
    if expires_delta is None:
        expires_delta = (
            timedelta(minutes=settings.JWT_ACCESS_EXPIRE_MINUTES)
            if token_type == "access"
            else timedelta(days=settings.JWT_REFRESH_EXPIRE_DAYS)
        )
    payload: Dict[str, Any] = {
        "sub": subject,
        "type": token_type,
        "iss": settings.JWT_ISSUER,
        "jti": secrets.token_hex(16),
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_jwt_token(token: str) -> Optional[Dict[str, Any]]:
    """Decode and validate a Trade Insight JWT token including signature, expiry, and issuer."""
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            issuer=settings.JWT_ISSUER,
        )
    except JWTError:
        return None


def extract_token_subject_id(payload: Optional[Dict[str, Any]]) -> Optional[int]:
    """Safely extract positive integer user ID from JWT claims without raising 500."""
    if not payload:
        return None
    sub = payload.get("sub")
    if sub is None:
        return None
    try:
        uid = int(sub)
        return uid if uid > 0 else None
    except (TypeError, ValueError):
        return None


_PBKDF2_ITERATIONS = 310_000


def hash_password(plain_password: str) -> str:
    """Hash an admin password with random 16-byte salt using PBKDF2-HMAC-SHA256."""
    if not plain_password or len(plain_password) < 8:
        raise ValueError("Password must be at least 8 characters")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        plain_password.encode("utf-8"),
        salt.encode("ascii"),
        _PBKDF2_ITERATIONS,
    )
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(plain_password: str, stored_hash: Optional[str]) -> bool:
    """Constant-time verification against a stored PBKDF2-HMAC-SHA256 hash."""
    if not plain_password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = parts[2]
        expected_hex = parts[3]
    except ValueError:
        return False
    if iterations < 100_000 or not salt or not expected_hex:
        return False
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        plain_password.encode("utf-8"),
        salt.encode("ascii"),
        iterations,
    ).hex()
    return hmac.compare_digest(derived, expected_hex)
