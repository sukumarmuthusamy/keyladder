"""FastAPI application factory.

``create_app(settings=None, *, clock=None, credential_tester=None, background_tasks=None)``

Lifespan: migrate (when AUTO_MIGRATE) → load + verify master key (fail closed) → import
``KEYLADDER_CREDENTIAL__*`` variables → issue a setup token if no owner exists → start
``app.state.background_tasks`` (each an ``async def task(app)``; cancelled on shutdown).

Integration hooks:

* ``app.state.background_tasks`` — list of ``Callable[[FastAPI], Awaitable[None]]`` started after startup
  (append before the app starts, or pass ``background_tasks=``).
* ``app.state.credential_tester`` — the :class:`~keyladder.services.credentials.CredentialTester` used by
  ``POST /admin/api/credentials/{id}/test`` (pass ``credential_tester=`` or assign before startup).
* ``app.state.ctx`` — the :class:`~keyladder.api.context.AppContext` (engine, sessionmaker, master key,
  clock, settings) once started.
* ``keyladder.api.v1.router`` is mounted at ``/v1`` if importable.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse

from keyladder import __version__
from keyladder.api.admin import build_admin_router
from keyladder.api.context import AppContext, BackgroundTask
from keyladder.api.errors import install_exception_handlers
from keyladder.api.health import router as health_router
from keyladder.api.middleware import (
    AccessLogMiddleware,
    BodySizeLimitMiddleware,
    ErrorBoundaryMiddleware,
    HostAllowlistMiddleware,
    RequestIdMiddleware,
    SecurityHeadersMiddleware,
)
from keyladder.api.static import STATIC_DIR, build_static_router
from keyladder.clock import Clock, SystemClock
from keyladder.db.tx import write_tx
from keyladder.runtime import open_runtime
from keyladder.security.local_peers import LocalPeers, resolve_local_peers
from keyladder.security.redaction import pin_quiet_loggers
from keyladder.security.server_lock import hold_server_lock
from keyladder.security.throttle import LoginThrottle
from keyladder.services import inference_setup
from keyladder.services import owner as owner_svc
from keyladder.services.credentials import CredentialTester, UnavailableCredentialTester
from keyladder.services.env_import import import_env_credentials
from keyladder.settings import Settings, env_file_path

log = logging.getLogger("keyladder.app")


def _load_v1_router() -> APIRouter | None:
    try:
        module = importlib.import_module("keyladder.api.v1")
    except ImportError:
        log.warning("data-plane router keyladder.api.v1 is not importable; /v1 is not served")
        return None
    router = getattr(module, "router", None)
    return router if isinstance(router, APIRouter) else None


def _existing_env_file() -> Path | None:
    path = Path(env_file_path())
    return path if path.is_file() else None


def _local_peers(settings: Settings) -> LocalPeers:
    peers = resolve_local_peers(settings.local_peers, settings.container_local)
    if peers.enabled:
        log.warning(
            "local peers enabled: %s will be treated like loopback for http sign-in and non-Secure cookies. "
            "This is only safe when the port is published on host loopback (e.g. 127.0.0.1:8787:8787).",
            peers.describe(),
            extra={"event": "local_peers"},
        )
    return peers


async def _startup(app: FastAPI, settings: Settings, clock: Clock, *, import_env: bool) -> AppContext:
    local_peers = _local_peers(settings)  # fails closed before anything else starts
    runtime = await open_runtime(settings, clock)
    tester: CredentialTester = getattr(app.state, "credential_tester", None) or UnavailableCredentialTester()
    ctx = AppContext(
        settings=settings,
        clock=clock,
        engine=runtime.engine,
        sessionmaker=runtime.sessionmaker,
        master_key=runtime.master_key,
        hasher=runtime.hasher,
        throttle=LoginThrottle(clock),
        credential_tester=tester,
        local_peers=local_peers,
    )
    if import_env:
        await import_env_credentials(
            ctx.sessionmaker,
            ctx.master_key,
            clock=clock,
            allow_update=settings.credential_import_update,
            env_file=_existing_env_file(),
        )
    async with ctx.sessionmaker() as db, write_tx(db):
        if not await owner_svc.owner_exists(db):
            token = await owner_svc.issue_setup_token(
                db, purpose="initial", clock=clock, ttl=timedelta(minutes=settings.setup_token_ttl_minutes)
            )
            owner_svc.announce_setup_url(owner_svc.setup_url(settings.host, settings.port, token), "initial")
    return ctx


def _openapi_router(app: FastAPI) -> APIRouter:
    """``GET /openapi.json`` for an authenticated owner session only (cookie + request token).

    The schema is not secret (the project is open source and ``openapi.json`` is committed for the
    dashboard's type generation), but a public endpoint fingerprints the exact build and its surface for
    anyone who can reach the port, so it is gated like every other admin route."""
    from keyladder.api.deps import require_owner

    router = APIRouter(include_in_schema=False, dependencies=[Depends(require_owner)])

    @router.get("/openapi.json")
    async def openapi() -> JSONResponse:
        return JSONResponse(app.openapi())

    return router


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    credential_tester: CredentialTester | None = None,
    background_tasks: list[BackgroundTask] | None = None,
    static_dir: Path | None = None,
    upstream_client: httpx.AsyncClient | None = None,
    demo: bool | None = None,
    import_env_credentials: bool | None = None,
) -> FastAPI:
    """``upstream_client``: HTTP client the provider adapters use (tests inject a transport to the mock
    upstream). ``demo``: demo mode (default: ``settings.demo``, i.e. ``KEYLADDER_DEMO`` from the environment
    or ``.env``); see ``keyladder.services.demo``.
    ``import_env_credentials``: import ``KEYLADDER_CREDENTIAL__*`` at startup (default:
    ``KEYLADDER_CREDENTIAL_IMPORT``); throwaway apps (eval lab, benchmark) pass False."""
    settings = settings or Settings()
    import_env = settings.credential_import if import_env_credentials is None else import_env_credentials
    pin_quiet_loggers()  # also when the app is embedded without configure_logging (review I1)
    from keyladder.providers.http import apply_upstream_settings

    apply_upstream_settings(settings)
    clock = clock or SystemClock()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ctx = await _startup(app, settings, clock, import_env=import_env)
        app.state.ctx = ctx
        # rotate-master-key refuses while this is held (final review F4)
        server_lock = hold_server_lock(settings.data_dir)
        try:
            await inference_setup.on_startup(app, ctx)
        except BaseException:
            app.state.ctx = None
            if server_lock is not None:
                server_lock.release()
            await ctx.engine.dispose()
            raise
        tasks = [asyncio.create_task(factory(app)) for factory in app.state.background_tasks]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            await inference_setup.on_shutdown(app)
            app.state.ctx = None
            if server_lock is not None:
                server_lock.release()
            await ctx.engine.dispose()

    app = FastAPI(
        title="Keyladder",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        # The schema is served only to the signed-in owner (see _openapi_router; review I3).
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.clock = clock
    app.state.ctx = None
    app.state.background_tasks = list(background_tasks or [])
    app.state.credential_tester = credential_tester
    inference_setup.configure_app(
        app, settings, upstream_client=upstream_client, demo=inference_setup.demo_requested(demo, settings)
    )

    install_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(build_admin_router())
    app.include_router(_openapi_router(app))
    v1 = _load_v1_router()
    if v1 is not None:
        app.include_router(v1, prefix="/v1")
    app.include_router(build_static_router(static_dir or STATIC_DIR))

    # Added innermost first: error boundary, body limit, host allowlist, security headers, access log,
    # request id (outermost).
    app.add_middleware(ErrorBoundaryMiddleware)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(HostAllowlistMiddleware, allowed_hosts=settings.allowed_hosts)
    app.add_middleware(SecurityHeadersMiddleware, hsts=lambda scope: scope.get("scheme") == "https")
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIdMiddleware)
    return app
