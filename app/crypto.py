"""Encryption for secrets we must keep (TMS API keys, raw phone numbers) and hashing for lookups.

``APP_SECRET`` may be any string: it is stretched into a Fernet key. Losing it only means stored
keys cannot be decrypted (the next eval call brings its own key), so there is no migration story.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.settings import get_settings

log = logging.getLogger("crypto")


@lru_cache
def _fernet(secret: str) -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def _secret() -> str:
    secret = get_settings().app_secret
    if not secret:
        # A stable per-process fallback is fine for local runs and tests; production sets APP_SECRET.
        log.warning("APP_SECRET is not set: using an insecure development secret")
        return "dev-only-insecure-secret"
    return secret


def encrypt(plain: str | None) -> str | None:
    return None if plain is None else _fernet(_secret()).encrypt(plain.encode()).decode()


def decrypt(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _fernet(_secret()).decrypt(token.encode()).decode()
    except InvalidToken:
        return None


def webhook_token(tenant_id: str) -> str:
    """Unguessable path segment for the TMS webhook, which is not signed. Derived, so nothing is stored."""
    return hmac.new(_secret().encode(), f"webhook:{tenant_id}".encode(), hashlib.sha256).hexdigest()[:32]


def session_token(expires_at: int, password: str) -> str:
    """Signed console session: ``<expiry>.<signature>``. The password is part of the signing key, so changing
    it ends every session, and a missing APP_SECRET alone does not let anyone forge one."""
    key = f"{_secret()}|{password}".encode()
    return f"{expires_at}.{hmac.new(key, f'ops-session:{expires_at}'.encode(), hashlib.sha256).hexdigest()}"


def session_valid(token: str | None, password: str, now: float) -> bool:
    try:
        expires_at = int((token or "").partition(".")[0])
    except ValueError:
        return False
    return expires_at > now and hmac.compare_digest((token or "").encode(), session_token(expires_at, password).encode())


def phone_hash(phone: str) -> str:
    """Stable hash for opt-out lookups; last 10 digits so +91 / 0 prefixes do not matter."""
    digits = "".join(ch for ch in phone if ch.isdigit())[-10:]
    return hashlib.sha256(f"phone:{digits}".encode()).hexdigest()
