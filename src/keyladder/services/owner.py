"""First-run setup, owner reset and login."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import MasterKeyState, Owner, SetupToken
from keyladder.db.tx import dialect_name
from keyladder.errors import ErrorCode, GatewayError
from keyladder.ids import new_ulid
from keyladder.security import passwords
from keyladder.security.sessions import revoke_all_sessions

log = logging.getLogger("keyladder.setup")

SETUP_TOKEN_PREFIX = "kls_"  # noqa: S105 - a prefix, not a secret
USERNAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._@-]{2,63}$"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def owner_exists(db: AsyncSession) -> bool:
    return bool((await db.execute(select(func.count()).select_from(Owner))).scalar_one())


async def get_owner(db: AsyncSession) -> Owner | None:
    return (await db.execute(select(Owner).limit(1))).scalar_one_or_none()


async def issue_setup_token(db: AsyncSession, *, purpose: str, clock: Clock, ttl: timedelta) -> str:
    """Invalidate every outstanding setup token and issue a new one (plaintext returned once)."""
    now = clock.now()
    await db.execute(
        update(SetupToken)
        .where(SetupToken.used_at.is_(None), SetupToken.invalidated_at.is_(None))
        .values(invalidated_at=now)
    )
    token = SETUP_TOKEN_PREFIX + secrets.token_urlsafe(32)
    db.add(
        SetupToken(
            id=new_ulid(clock),
            token_digest=_digest(token),
            purpose=purpose,
            created_at=now,
            expires_at=now + ttl,
        )
    )
    await db.flush()
    return token


def setup_url(host: str, port: int, token: str) -> str:
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host  # noqa: S104  # nosec B104
    if ":" in shown and not shown.startswith("["):
        shown = f"[{shown}]"
    return f"http://{shown}:{port}/setup?token={token}"


def announce_setup_url(url: str, purpose: str) -> None:
    what = "create the owner account" if purpose == "initial" else "reset the owner account"
    banner = "=" * 78
    log.warning(
        "%s\nKeyladder needs setup. Open this one-time link to %s:\n\n    %s\n\n"
        "The link expires and stops working after first use.\n%s",
        banner,
        what,
        url,
        banner,
        extra={"event": "setup_token_issued"},
    )


async def _valid_setup_token(db: AsyncSession, token: str, clock: Clock) -> SetupToken:
    now = clock.now()
    candidates = (
        await db.execute(
            select(SetupToken).where(SetupToken.used_at.is_(None), SetupToken.invalidated_at.is_(None))
        )
    ).scalars()
    supplied = _digest(token).encode("ascii")
    match: SetupToken | None = None
    for row in candidates:
        if hmac.compare_digest(supplied, row.token_digest.encode("ascii")):
            match = row
    if match is None or match.expires_at <= now:
        raise GatewayError(ErrorCode.setup_token_invalid, "setup token is invalid or expired", 401)
    return match


@dataclass(frozen=True)
class SetupOutcome:
    owner: Owner
    purpose: str


async def complete_setup(
    db: AsyncSession, *, token: str, username: str, password: str, clock: Clock
) -> SetupOutcome:
    """Consume ``token`` and create the owner (``initial``) or replace its credentials (``reset``).

    Must run inside :func:`~keyladder.db.tx.write_tx`. Concurrent setups are serialised: SQLite holds the
    write lock (``BEGIN IMMEDIATE``); PostgreSQL locks the singleton ``master_key_state`` row first. The
    token is consumed with a conditional UPDATE, so exactly one caller can use it (security review F10)."""
    await _lock_setup(db)
    row = await _valid_setup_token(db, token, clock)
    passwords.validate_password_policy(password, username=username)
    now = clock.now()
    owners = (await db.execute(select(Owner).order_by(Owner.created_at))).scalars().all()
    if len(owners) > 1:
        raise GatewayError(ErrorCode.conflict, "more than one owner account exists; refusing setup", 409)
    owner = owners[0] if owners else None
    if row.purpose == "initial" and owner is not None:
        raise GatewayError(ErrorCode.setup_already_complete, "setup is already complete", 409)
    consumed = await db.execute(
        update(SetupToken)
        .where(SetupToken.id == row.id, SetupToken.used_at.is_(None), SetupToken.invalidated_at.is_(None))
        .values(used_at=now)
    )
    if getattr(consumed, "rowcount", 0) != 1:
        raise GatewayError(ErrorCode.setup_token_invalid, "setup token is invalid or expired", 401)
    password_hash = await asyncio.to_thread(passwords.hash_password, password)
    if owner is None:
        owner = Owner(
            id=new_ulid(clock),
            username=username,
            password_hash=password_hash,
            created_at=now,
            updated_at=now,
            password_changed_at=now,
        )
        db.add(owner)
    else:
        owner.username = username
        owner.password_hash = password_hash
        owner.updated_at = now
        owner.password_changed_at = now
        await revoke_all_sessions(db, owner.id, clock=clock)
    await db.flush()
    return SetupOutcome(owner, row.purpose)


async def _lock_setup(db: AsyncSession) -> None:
    if dialect_name(db) == "postgresql":
        await db.execute(select(MasterKeyState.id).where(MasterKeyState.id == 1).with_for_update())


async def authenticate_owner(db: AsyncSession, username: str, password: str, *, clock: Clock) -> Owner | None:
    """Verify credentials; upgrades the stored hash if Argon2 parameters changed."""
    owner = (await db.execute(select(Owner).where(Owner.username == username))).scalar_one_or_none()
    # Argon2 runs in a worker thread so a sign-in never stalls the event loop.
    if owner is None:
        await asyncio.to_thread(passwords.burn_verification_time, password)
        return None
    result = await asyncio.to_thread(passwords.verify_password, owner.password_hash, password)
    if not result.ok:
        return None
    now = clock.now()
    if result.new_hash is not None:
        owner.password_hash = result.new_hash
        owner.updated_at = now
    owner.last_login_at = now
    await db.flush()
    return owner


async def change_password(
    db: AsyncSession, owner: Owner, *, current: str, new: str, clock: Clock, keep_session_id: str | None
) -> None:
    if not passwords.verify_password(owner.password_hash, current).ok:
        raise GatewayError(ErrorCode.invalid_credentials, "current password is incorrect", 400)
    passwords.validate_password_policy(new, username=owner.username)
    now = clock.now()
    owner.password_hash = passwords.hash_password(new)
    owner.password_changed_at = now
    owner.updated_at = now
    await revoke_all_sessions(db, owner.id, clock=clock, except_id=keep_session_id)
    await db.flush()
