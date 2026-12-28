"""Password hashing, tokens and role permissions. Standard library only."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

# OWASP-recommended scrypt settings (about 32 MB per hash).
_N, _R, _P = 2**15, 8, 3
_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LENGTH = 12

VIEW = "view"
MANAGE = "manage"  # edit tickets, start and answer the agent
APPROVE = "approve"  # decide on low and medium risk actions
APPROVE_ELEVATED = "approve_elevated"  # decide on high risk actions
ADMINISTER = "administer"  # manage staff accounts

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "admin": frozenset({VIEW, MANAGE, APPROVE, APPROVE_ELEVATED, ADMINISTER}),
    "it_support": frozenset({VIEW, MANAGE}),
    "approver": frozenset({VIEW, APPROVE}),
    "viewer": frozenset({VIEW}),
}


def has_permission(role: str, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=32
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _N, _R, _P)
    encoded = [base64.b64encode(part).decode() for part in (salt, digest)]
    return f"scrypt${_N}${_R}${_P}${encoded[0]}${encoded[1]}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        actual = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
        return hmac.compare_digest(actual, base64.b64decode(digest))
    except ValueError:
        return False


# Checked when the user does not exist, so login takes the same time either way.
DUMMY_HASH = f"scrypt${_N}${_R}${_P}${'A' * 22}==${'A' * 43}="


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Tokens are 256-bit random, so a plain SHA-256 is enough to store them safely."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token(session_token: str) -> str:
    """Derived from the HttpOnly session token, which page scripts and other sites cannot read."""
    return hashlib.sha256(f"csrf:{session_token}".encode()).hexdigest()


def tokens_match(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
