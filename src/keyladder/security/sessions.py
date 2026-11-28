"""Owner sessions: opaque random tokens, stored only as SHA-256 digests.

The cookie is HttpOnly and SameSite=Strict, and Secure whenever the request arrived over HTTPS or remote
access is enabled. A session ends at the first of: idle timeout (no request for
``SESSION_IDLE_MINUTES``), absolute timeout (``SESSION_ABSOLUTE_HOURS`` after login), explicit revoke.

Each session also has a random *request token* (sent as ``X-CSRF-Token``), stored only as a digest. It is
returned once, by login/setup, and the dashboard keeps it in origin-scoped storage. Every authenticated
admin request must carry it, GETs included. The cookie alone is therefore not a credential: browsers
send cookies to every port of a host, but other ports cannot read this origin's storage (security review
F14). The cookie name carries the port, so several local installations do not overwrite each other's
cookie.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import Owner, OwnerSession
from keyladder.ids import new_ulid
from keyladder.settings import Settings

SESSION_COOKIE_PREFIX = "keyladder_session"
TOUCH_INTERVAL = timedelta(seconds=60)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def cookie_name(port: int) -> str:
    return f"{SESSION_COOKIE_PREFIX}_{port}"


def new_request_token() -> str:
    return secrets.token_urlsafe(32)


def request_token_matches(supplied: str | None, expected_digest: str) -> bool:
    if not supplied:
        return False
    return hmac.compare_digest(token_digest(supplied).encode("ascii"), expected_digest.encode("ascii"))


@dataclass(frozen=True)
class SessionLifetimes:
    idle: timedelta
    absolute: timedelta

    @classmethod
    def from_settings(cls, settings: Settings) -> SessionLifetimes:
        return cls(
            idle=timedelta(minutes=settings.session_idle_minutes),
            absolute=timedelta(hours=settings.session_absolute_hours),
        )


def session_is_active(row: OwnerSession, now: datetime, lifetimes: SessionLifetimes) -> bool:
    if row.revoked_at is not None:
        return False
    if now >= row.expires_at:
        return False
    return now < row.last_seen_at + lifetimes.idle


async def create_session(
    db: AsyncSession,
    owner: Owner,
    *,
    lifetimes: SessionLifetimes,
    clock: Clock,
    user_agent_hash: str | None,
    source_ip_hash: str | None,
) -> tuple[OwnerSession, str, str]:
    """Insert a session row; returns it with the plaintext cookie token and request (CSRF) token."""
    token = new_token()
    request_token = new_request_token()
    now = clock.now()
    row = OwnerSession(
        id=new_ulid(clock),
        token_digest=token_digest(token),
        csrf_token_digest=token_digest(request_token),
        owner_id=owner.id,
        created_at=now,
        last_seen_at=now,
        expires_at=now + lifetimes.absolute,
        revoked_at=None,
        user_agent_hash=user_agent_hash,
        source_ip_hash=source_ip_hash,
    )
    db.add(row)
    await db.flush()
    return row, token, request_token


async def find_active_session(
    db: AsyncSession, token: str, *, lifetimes: SessionLifetimes, clock: Clock
) -> OwnerSession | None:
    row = (
        await db.execute(select(OwnerSession).where(OwnerSession.token_digest == token_digest(token)))
    ).scalar_one_or_none()
    if row is None or not session_is_active(row, clock.now(), lifetimes):
        return None
    return row


def needs_touch(row: OwnerSession, now: datetime) -> bool:
    return now - row.last_seen_at >= TOUCH_INTERVAL


async def revoke_session(db: AsyncSession, session_id: str, *, clock: Clock) -> bool:
    result = await db.execute(
        update(OwnerSession)
        .where(OwnerSession.id == session_id, OwnerSession.revoked_at.is_(None))
        .values(revoked_at=clock.now())
    )
    return bool(getattr(result, "rowcount", 0))


async def revoke_all_sessions(
    db: AsyncSession, owner_id: str, *, clock: Clock, except_id: str | None = None
) -> int:
    stmt = update(OwnerSession).where(OwnerSession.owner_id == owner_id, OwnerSession.revoked_at.is_(None))
    if except_id is not None:
        stmt = stmt.where(OwnerSession.id != except_id)
    result = await db.execute(stmt.values(revoked_at=clock.now()))
    return int(getattr(result, "rowcount", 0))


async def list_active_sessions(
    db: AsyncSession, owner_id: str, *, lifetimes: SessionLifetimes, clock: Clock
) -> list[OwnerSession]:
    rows = (
        await db.execute(
            select(OwnerSession)
            .where(OwnerSession.owner_id == owner_id, OwnerSession.revoked_at.is_(None))
            .order_by(OwnerSession.created_at.desc())
        )
    ).scalars()
    now = clock.now()
    return [row for row in rows if session_is_active(row, now, lifetimes)]
