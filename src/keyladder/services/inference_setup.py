"""Data-plane wiring for the app factory: gateway runtime, catalog sync, reconciler, demo mode, tester."""

from __future__ import annotations

import logging

import httpx
from fastapi import FastAPI

from keyladder.api.context import AppContext
from keyladder.db.tx import write_tx
from keyladder.services.audit import SYSTEM
from keyladder.services.catalog_sync import sync_catalog
from keyladder.services.credential_tester import AdapterCredentialTester
from keyladder.services.inference_runtime import GatewayRuntime
from keyladder.services.reconciler import DEFAULT_INTERVAL_S, reconciler_task
from keyladder.settings import Settings

log = logging.getLogger("keyladder.app")


def demo_requested(explicit: bool | None, settings: Settings) -> bool:
    """``create_app(demo=...)`` / ``serve --demo`` first, else ``KEYLADDER_DEMO`` (environment or .env)."""
    if explicit is not None:
        return explicit
    return settings.demo


def configure_app(
    app: FastAPI, settings: Settings, *, upstream_client: httpx.AsyncClient | None, demo: bool
) -> None:
    """Called by ``create_app`` before the routers that must come after the demo mount."""
    app.state.demo = demo
    app.state.reconcile_interval_s = DEFAULT_INTERVAL_S
    app.state.upstream_client = upstream_client
    app.state.gateway = None
    app.state.demo_mock_app = None
    if demo:
        from keyladder.mock_upstream.server import MockConfig
        from keyladder.mock_upstream.server import create_app as create_mock_app
        from keyladder.services.demo import mount_demo_upstream

        mock_app = create_mock_app(MockConfig())
        app.state.demo_mock_app = mock_app
        mount_demo_upstream(app, mock_app)
    if app.state.credential_tester is None:
        app.state.credential_tester = AdapterCredentialTester(app)
    app.state.background_tasks.append(reconciler_task)


def _default_client(app: FastAPI) -> httpx.AsyncClient:
    from keyladder.providers.http import make_http_client

    mock_app = app.state.demo_mock_app
    if mock_app is None:
        return make_http_client()
    from keyladder.services.demo import DemoUpstreamTransport

    inner = httpx.AsyncHTTPTransport(trust_env=False, retries=0)
    return httpx.AsyncClient(
        transport=DemoUpstreamTransport(mock_app, inner),
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(60.0, connect=10.0),
        headers={"User-Agent": "keyladder"},
    )


async def on_startup(app: FastAPI, ctx: AppContext) -> None:
    client = app.state.upstream_client
    owns = client is None
    runtime = GatewayRuntime.create(http=client or _default_client(app))
    runtime.owns_http = owns
    app.state.gateway = runtime
    async with ctx.sessionmaker() as db, write_tx(db):
        report = await sync_catalog(db, clock=ctx.clock)
    log.info(
        "catalog %s synced: %d created, %d updated, %d removed",
        report.catalog_version,
        len(report.created),
        len(report.updated),
        len(report.removed),
        extra={"event": "catalog_synced", "count": len(report.created) + len(report.updated)},
    )
    if app.state.demo:
        from keyladder.services.demo import seed_demo

        async with ctx.sessionmaker() as db, write_tx(db):
            changes = await seed_demo(
                db, master=ctx.master_key, clock=ctx.clock, port=ctx.settings.port, actor=SYSTEM
            )
        log.warning(
            "DEMO MODE: mock providers with fake credentials are configured (%d changes); "
            "remove them with `keyladder demo --remove`",
            changes,
            extra={"event": "demo_seeded", "count": changes},
        )


async def on_shutdown(app: FastAPI) -> None:
    runtime = getattr(app.state, "gateway", None)
    if isinstance(runtime, GatewayRuntime):
        await runtime.close()
    app.state.gateway = None
