"""Owner password hashing with Argon2id (argon2-cffi RFC 9106 defaults), rehash-on-login."""

from __future__ import annotations

from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from keyladder.errors import ErrorCode, GatewayError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 1024

_hasher = PasswordHasher()  # Argon2id, t=3, m=64 MiB, p=4
_dummy_hash: str | None = None


def set_hasher(hasher: PasswordHasher) -> None:
    """Replace the hasher (tests use cheaper parameters). Clears the cached dummy hash."""
    global _hasher, _dummy_hash
    _hasher = hasher
    _dummy_hash = None


def current_hasher() -> PasswordHasher:
    return _hasher


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    new_hash: str | None = None  # set when the stored hash should be upgraded


def validate_password_policy(password: str, *, username: str | None = None) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise GatewayError(
            ErrorCode.weak_password, f"password must be at least {MIN_PASSWORD_LENGTH} characters", 400
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise GatewayError(ErrorCode.weak_password, "password is too long", 400)
    if username and password.lower() == username.lower():
        raise GatewayError(ErrorCode.weak_password, "password must differ from the username", 400)
    if len(set(password)) < 4:
        raise GatewayError(ErrorCode.weak_password, "password is too repetitive", 400)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> VerifyResult:
    try:
        _hasher.verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return VerifyResult(ok=False)
    if _hasher.check_needs_rehash(stored_hash):
        return VerifyResult(ok=True, new_hash=_hasher.hash(password))
    return VerifyResult(ok=True)


def burn_verification_time(password: str) -> None:
    """Spend the same work as a real verification (used when the username is unknown)."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = _hasher.hash("keyladder-dummy-password")
    verify_password(_dummy_hash, password)
