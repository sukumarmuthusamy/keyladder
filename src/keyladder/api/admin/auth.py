"""Setup, login/logout, current session and session management."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from keyladder.api.admin.common import Ok, StrictModel
from keyladder.api.deps import DB, Ctx, Principal, anonymous_actor, client_ip
from keyladder.db.models import Owner
from keyladder.db.tx import write_tx
from keyladder.errors import ErrorCode, GatewayError, not_found
from keyladder.security.csrf import CSRF_HEADER, check_origin
from keyladder.security.passwords import MAX_PASSWORD_LENGTH
from keyladder.security.sessions import (
    cookie_name,
    create_session,
    find_active_session,
    list_active_sessions,
    request_token_matches,
    revoke_session,
)
from keyladder.services import owner as owner_svc
from keyladder.services.audit import record_audit
from keyladder.settings import is_loopback_host

log = logging.getLogger("keyladder.auth")

router = APIRouter(tags=["auth"])
public_router = APIRouter(tags=["auth"])


class SetupStatus(BaseModel):
    needs_setup: bool


class SetupRequest(StrictModel):
    token: str = Field(min_length=8, max_length=256)
    username: str = Field(pattern=owner_svc.USERNAME_PATTERN)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class LoginRequest(StrictModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class SessionInfo(BaseModel):
    authenticated: bool
    needs_setup: bool = False
    username: str | None = None
    csrf_token: str | None = Field(
        default=None,
        description="request token, returned only by login/setup; send it as X-CSRF-Token on every request",
    )
    token_required: bool = Field(
        default=False, description="a session cookie exists but the request token was missing or wrong"
    )
    session_id: str | None = None
    expires_at: datetime | None = None
    idle_expires_at: datetime | None = None


class MeOut(BaseModel):
    username: str
    created_at: datetime
    last_login_at: datetime | None
    password_changed_at: datetime


class PasswordChange(StrictModel):
    current_password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class SessionOut(BaseModel):
    id: str
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    current: bool
    user_agent_hash: str | None


def _cookie_secure(request: Request, ctx: Ctx) -> bool:
    if request.url.scheme == "https":
        return True
    if ctx.local_peers.contains(client_ip(request)):
        return False  # the host's own browser on http://localhost (container port on host loopback)
    return ctx.settings.allow_remote and not ctx.settings.insecure_http


def _require_tls(request: Request, ctx: Ctx) -> None:
    """With remote access on, a remote client must arrive over https (directly or via a trusted proxy).
    Checked before the setup token is consumed or a password is verified (security review F11)."""
    if not ctx.settings.allow_remote or ctx.settings.insecure_http or request.url.scheme == "https":
        return
    peer = client_ip(request)
    if peer is not None and (is_loopback_host(peer) or ctx.local_peers.contains(peer)):
        return
    log.warning(
        "refused plain-http sign-in from %s (use https, or in a container with the port published on host "
        "loopback only, KEYLADDER_CONTAINER_LOCAL=true or KEYLADDER_LOCAL_PEERS=<this address>/32)",
        peer,
        extra={"event": "tls_required"},
    )
    raise GatewayError(
        ErrorCode.tls_required,
        "remote sign-in requires https; put Keyladder behind a TLS proxy (KEYLADDER_TRUSTED_PROXIES)",
        400,
    )


def _set_cookie(response: Response, request: Request, ctx: Ctx, token: str) -> None:
    response.set_cookie(
        cookie_name(ctx.settings.port),
        token,
        max_age=int(ctx.lifetimes.absolute.total_seconds()),
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request, ctx),
        path="/",
    )


def _clear_cookie(response: Response, request: Request, ctx: Ctx) -> None:
    response.delete_cookie(
        cookie_name(ctx.settings.port),
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request, ctx),
        path="/",
    )


def _ua_hash(request: Request) -> str | None:
    ua = request.headers.get("user-agent")
    return hashlib.sha256(ua.encode("utf-8")).hexdigest() if ua else None


async def _start_session(request: Request, response: Response, ctx: Ctx, db: DB, owner: Owner) -> SessionInfo:
    row, token, request_token = await create_session(
        db,
        owner,
        lifetimes=ctx.lifetimes,
        clock=ctx.clock,
        user_agent_hash=_ua_hash(request),
        source_ip_hash=ctx.hasher.hash(client_ip(request)),
    )
    _set_cookie(response, request, ctx, token)
    return SessionInfo(
        authenticated=True,
        username=owner.username,
        csrf_token=request_token,
        session_id=row.id,
        expires_at=row.expires_at,
        idle_expires_at=row.last_seen_at + ctx.lifetimes.idle,
    )


@public_router.get("/setup/status", response_model=SetupStatus)
async def setup_status(db: DB) -> SetupStatus:
    return SetupStatus(needs_setup=not await owner_svc.owner_exists(db))


@public_router.post("/setup", response_model=SessionInfo, status_code=201)
async def complete_setup(
    body: SetupRequest, request: Request, response: Response, ctx: Ctx, db: DB
) -> SessionInfo:
    """Create (or, with a reset token, replace) the owner account using a one-time setup token."""
    check_origin(request, ctx.settings.trusted_origins)
    _require_tls(request, ctx)
    async with write_tx(db):
        outcome = await owner_svc.complete_setup(
            db, token=body.token, username=body.username, password=body.password, clock=ctx.clock
        )
        actor = anonymous_actor(request, ctx, f"owner:{outcome.owner.username}")
        await record_audit(
            db,
            actor,
            f"owner.setup_{outcome.purpose}",
            "owner",
            outcome.owner.id,
            clock=ctx.clock,
            details={"username": outcome.owner.username},
        )
        return await _start_session(request, response, ctx, db, outcome.owner)


@public_router.get("/session", response_model=SessionInfo)
async def current_session(request: Request, ctx: Ctx, db: DB) -> SessionInfo:
    """Session state for the dashboard. ``authenticated`` is true only when the cookie *and* the
    ``X-CSRF-Token`` request token (returned once by login/setup) are both valid. The token itself is
    never returned here (``csrf_token`` is always null): holding the cookie is not enough to obtain it."""
    token = request.cookies.get(cookie_name(ctx.settings.port))
    if token:
        row = await find_active_session(db, token, lifetimes=ctx.lifetimes, clock=ctx.clock)
        owner = await db.get(Owner, row.owner_id) if row else None
        if row is not None and owner is not None:
            if not request_token_matches(request.headers.get(CSRF_HEADER), row.csrf_token_digest):
                return SessionInfo(authenticated=False, token_required=True)
            return SessionInfo(
                authenticated=True,
                username=owner.username,
                csrf_token=None,
                session_id=row.id,
                expires_at=row.expires_at,
                idle_expires_at=row.last_seen_at + ctx.lifetimes.idle,
            )
    return SessionInfo(authenticated=False, needs_setup=not await owner_svc.owner_exists(db))


@public_router.post("/login", response_model=SessionInfo)
async def login(body: LoginRequest, request: Request, response: Response, ctx: Ctx, db: DB) -> SessionInfo:
    check_origin(request, ctx.settings.trusted_origins)
    _require_tls(request, ctx)
    ip = client_ip(request)
    # Reserve the attempt (counted as a failure until it succeeds) before any await: concurrent bursts
    # cannot all pass the check.
    wait = ctx.throttle.begin(body.username, ip)
    if wait > 0:
        raise GatewayError(
            ErrorCode.login_throttled,
            "too many failed sign-in attempts; try again later",
            429,
            retry_after=wait,
        )
    info: SessionInfo | None = None
    async with write_tx(db):
        owner = await owner_svc.authenticate_owner(db, body.username, body.password, clock=ctx.clock)
        if owner is None:
            await record_audit(
                db, anonymous_actor(request, ctx), "owner.login_failed", "owner", None, clock=ctx.clock
            )
        else:
            await record_audit(
                db,
                anonymous_actor(request, ctx, f"owner:{owner.username}"),
                "owner.login",
                "owner",
                owner.id,
                clock=ctx.clock,
            )
            info = await _start_session(request, response, ctx, db, owner)
    if info is None:
        raise GatewayError(ErrorCode.invalid_credentials, "invalid username or password", 401)
    ctx.throttle.record_success(body.username, ip)
    return info


@router.post("/logout", response_model=Ok)
async def logout(request: Request, response: Response, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    async with write_tx(db):
        await revoke_session(db, owner.session_id, clock=ctx.clock)
        await record_audit(db, owner.actor, "owner.logout", "session", owner.session_id, clock=ctx.clock)
    _clear_cookie(response, request, ctx)
    return Ok()


@router.get("/me", response_model=MeOut)
async def me(db: DB, owner: Principal) -> MeOut:
    row = await db.get(Owner, owner.owner_id)
    if row is None:
        raise not_found("owner")
    return MeOut(
        username=row.username,
        created_at=row.created_at,
        last_login_at=row.last_login_at,
        password_changed_at=row.password_changed_at,
    )


@router.post("/me/password", response_model=Ok)
async def change_password(body: PasswordChange, ctx: Ctx, db: DB, owner: Principal) -> Ok:
    """Change the owner password; every other session is revoked."""
    async with write_tx(db):
        row = await db.get(Owner, owner.owner_id)
        if row is None:
            raise not_found("owner")
        await owner_svc.change_password(
            db,
            row,
            current=body.current_password,
            new=body.new_password,
            clock=ctx.clock,
            keep_session_id=owner.session_id,
        )
        await record_audit(db, owner.actor, "owner.password_change", "owner", row.id, clock=ctx.clock)
    return Ok()


@router.get("/sessions", response_model=list[SessionOut])
async def sessions(ctx: Ctx, db: DB, owner: Principal) -> list[SessionOut]:
    rows = await list_active_sessions(db, owner.owner_id, lifetimes=ctx.lifetimes, clock=ctx.clock)
    return [
        SessionOut(
            id=r.id,
            created_at=r.created_at,
            last_seen_at=r.last_seen_at,
            expires_at=r.expires_at,
            current=r.id == owner.session_id,
            user_agent_hash=r.user_agent_hash[:12] if r.user_agent_hash else None,
        )
        for r in rows
    ]


@router.delete("/sessions/{session_id}", response_model=Ok)
async def revoke(
    session_id: str, request: Request, response: Response, ctx: Ctx, db: DB, owner: Principal
) -> Ok:
    async with write_tx(db):
        active = {
            r.id
            for r in await list_active_sessions(db, owner.owner_id, lifetimes=ctx.lifetimes, clock=ctx.clock)
        }
        if session_id not in active:
            raise not_found("session")
        await revoke_session(db, session_id, clock=ctx.clock)
        await record_audit(db, owner.actor, "session.revoke", "session", session_id, clock=ctx.clock)
    if session_id == owner.session_id:
        _clear_cookie(response, request, ctx)
    return Ok()
