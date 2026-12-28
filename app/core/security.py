import base64
import hashlib
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from jose import JWTError, jwt

from app.core.config import get_settings

settings = get_settings()


def _derive_aes_key(raw_secret: str) -> bytes:
    """Derive a deterministic 256-bit AES key from AUTH_ENCRYPTION_KEY."""
    return hashlib.sha256(raw_secret.encode("utf-8")).digest()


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
    """Decrypt AES-256-GCM encrypted token."""
    if not token:
        return ""
    key = _derive_aes_key(settings.AUTH_ENCRYPTION_KEY)
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    nonce, ciphertext = raw[:12], raw[12:]
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(nonce, ciphertext, None).decode("utf-8")


def create_jwt_token(
    subject: str,
    token_type: str = "access",
    extra_claims: Optional[Dict[str, Any]] = None,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """Create a signed Trade Insight JWT token."""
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
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_jwt_token(token: str) -> Optional[Dict[str, Any]]:
    """Decode and validate a Trade Insight JWT token."""
    try:
        return jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        return None
