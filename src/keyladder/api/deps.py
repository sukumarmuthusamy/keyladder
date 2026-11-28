"""FastAPI dependencies for the control plane: context, DB session, owner authentication."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.api.context import AppContext
from keyladder.db.models import Owner, OwnerSession
from keyladder.db.tx import write_tx
from keyladder.errors import ErrorCode, GatewayError
from keyladder.security.csrf import CSRF_HEADER, SAFE_METHODS, check_csrf_token, check_origin
from keyladder.security.sessions import cookie_name, find_active_session, needs_touch, request_token_matches
from keyladder.services.audit import Actor


def get_ctx(request: Request) -> AppContext:
    ctx = getattr(request.app.state, "ctx", None)
    if not isinstance(ctx, AppContext):
        raise GatewayError(ErrorCode.service_unavailable, "service is starting", 503, retryable=True)
    return ctx


Ctx = Annotated[AppContext, Depends(get_ctx)]


async def get_db(ctx: Ctx) -> AsyncIterator[AsyncSession]:
    async with ctx.sessionmaker() as session:
        yield session


DB = Annotated[AsyncSession, Depends(get_db)]


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@dataclass(frozen=True)
class OwnerPrincipal:
    owner_id: str
    username: str
    session_id: str
    session_token: str
    actor: Actor


def _reject_api_keys(request: Request) -> None:
    if any(request.headers.get(h) for h in ("authorization", "x-api-key", "api-key")):
        raise GatewayError(
            ErrorCode.api_key_not_allowed,
            "the admin API does not accept API keys; sign in to the dashboard",
            401,
        )


async def require_owner(request: Request, ctx: Ctx, db: DB) -> OwnerPrincipal:
    """Authenticate the owner session: cookie + the session's request token (``X-CSRF-Token``) on every
    request; state-changing methods additionally need a same-origin ``Origin``.

    Leaves ``db`` without an open transaction so handlers can start ``write_tx``.
    """
    _reject_api_keys(request)
    token = request.cookies.get(cookie_name(ctx.settings.port))
    if not token:
        raise GatewayError(ErrorCode.authentication_required, "authentication required", 401)
    if request.method not in SAFE_METHODS:
        check_origin(request, ctx.settings.trusted_origins)
    row = await find_active_session(db, token, lifetimes=ctx.lifetimes, clock=ctx.clock)
    owner = await db.get(Owner, row.owner_id) if row is not None else None
    if row is None or owner is None:
        await db.rollback()
        raise GatewayError(ErrorCode.session_expired, "session expired or invalid; sign in again", 401)
    principal = OwnerPrincipal(
        owner_id=owner.id,
        username=owner.username,
        session_id=row.id,
        session_token=token,
        actor=Actor(
            f"owner:{owner.username}",
            request_id=getattr(request.state, "request_id", None),
            source_ip_hash=ctx.hasher.hash(client_ip(request)),
        ),
    )
    touch = needs_touch(row, ctx.clock.now())
    expected = row.csrf_token_digest
    await db.rollback()
    if request.method not in SAFE_METHODS:
        check_csrf_token(request, expected)
    elif not request_token_matches(request.headers.get(CSRF_HEADER), expected):
        # The cookie alone is not a credential (other localhost ports receive it too).
        raise GatewayError(
            ErrorCode.authentication_required, "request token missing or invalid; sign in again", 401
        )
    if touch:
        async with write_tx(db):
            await db.execute(
                update(OwnerSession)
                .where(OwnerSession.id == principal.session_id)
                .values(last_seen_at=ctx.clock.now())
            )
    return principal


Principal = Annotated[OwnerPrincipal, Depends(require_owner)]


def anonymous_actor(request: Request, ctx: AppContext, name: str = "anonymous") -> Actor:
    return Actor(
        name,
        request_id=getattr(request.state, "request_id", None),
        source_ip_hash=ctx.hasher.hash(client_ip(request)),
    )
