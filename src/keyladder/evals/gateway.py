"""A fresh, isolated gateway per scenario.

Each scenario gets its own temporary directory with a new SQLite database, a throwaway master key, a fake
clock and the :class:`~keyladder.evals.upstream.ScriptedUpstream` transport. Nothing touches the caller's
data directory, database, ledger or environment-provided credentials:

* the settings are built with ``_env_file=None`` and an explicit database URL and master key;
* credentials the app imports at startup from ``KEYLADDER_CREDENTIAL__*`` variables or a ``.env`` file
  are deleted from the temporary database before the scenario is applied (they never receive a request);
* the provider adapters only ever see the in-process scripted transport, and the egress guard resolves
  provider hosts to a documentation address without DNS.

Logs emitted while the gateway serves the scenario are captured (for leak probes) and are not forwarded
to the console below ERROR, so the one-time setup link of the throwaway database is never printed.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import hashlib
import logging
import shutil
import tempfile
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import delete, select

from keyladder.clock import FakeClock
from keyladder.db.models import Credential, DeploymentHealth, ModelEntry, Owner, Project, VirtualKey
from keyladder.db.tx import write_tx
from keyladder.evals.schema import GatewaySpec, Scenario, split_deployment
from keyladder.evals.upstream import ScriptedUpstream
from keyladder.ids import new_ulid
from keyladder.security.crypto import MasterKey
from keyladder.security.sessions import cookie_name, create_session
from keyladder.security.virtual_keys import generate_token
from keyladder.services import app_settings
from keyladder.services.audit import SYSTEM
from keyladder.services.config_io import ConfigDoc, apply_document
from keyladder.settings import Settings

#: fixed start time of every scenario's fake clock (determinism).
EVAL_EPOCH = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
DOC_ADDRESS = "93.184.216.34"  # documentation address: provider hosts "resolve" here, no DNS lookups

# --------------------------------------------------------------------------- log capture

_SINK: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("eval_log_sink", default=None)
_install_lock = threading.Lock()
_install_count = 0
_saved: tuple[int, bool] | None = None


class _CaptureHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        sink = _SINK.get()
        if sink is None:
            return
        try:
            text = record.getMessage()
        except Exception:  # pragma: no cover - malformed record
            text = str(record.msg)
        extras = " ".join(f"{k}={v}" for k, v in record.__dict__.items() if k not in _STANDARD)
        exc = self.formatter.formatException(record.exc_info) if record.exc_info and self.formatter else ""
        sink.append(f"{record.levelname} {record.name}: {text} {extras} {exc}")


class _ForwardHandler(logging.Handler):
    """Re-emits records to the root handlers as if the keyladder logger still propagated, except that
    records produced while serving an evaluation are only forwarded at ERROR and above."""

    def __init__(self, threshold: int) -> None:
        super().__init__(logging.DEBUG)
        self.threshold = threshold

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < self.threshold:
            return
        if _SINK.get() is not None and record.levelno < logging.ERROR:
            return
        for handler in logging.getLogger().handlers:
            if record.levelno >= handler.level:
                handler.handle(record)


_STANDARD = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}
_capture = _CaptureHandler(logging.DEBUG)
_capture.setFormatter(logging.Formatter())
_forward: _ForwardHandler | None = None


def _install() -> None:
    global _install_count, _saved, _forward
    with _install_lock:
        _install_count += 1
        if _install_count > 1:
            return
        logger = logging.getLogger("keyladder")
        _saved = (logger.level, logger.propagate)
        _forward = _ForwardHandler(logger.getEffectiveLevel())
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(_capture)
        logger.addHandler(_forward)


def _uninstall() -> None:
    global _install_count, _saved, _forward
    with _install_lock:
        _install_count -= 1
        if _install_count > 0:
            return
        logger = logging.getLogger("keyladder")
        logger.removeHandler(_capture)
        if _forward is not None:
            logger.removeHandler(_forward)
        if _saved is not None:
            logger.setLevel(_saved[0])
            logger.propagate = _saved[1]
        _saved = None
        _forward = None


@contextlib.contextmanager
def capture_logs() -> Any:
    sink: list[str] = []
    _install()
    token = _SINK.set(sink)
    try:
        yield sink
    finally:
        _SINK.reset(token)
        _uninstall()


# --------------------------------------------------------------------------- fake secrets


def fake_secret(scenario_id: str, credential: str) -> str:
    """Deterministic, obviously fake, and deliberately *not* shaped like any real provider key, so a
    leak is only scrubbed if the gateway scrubs the exact secret (not by a key-shape pattern)."""
    digest = hashlib.sha256(f"{scenario_id}\x00{credential}".encode()).hexdigest()[:28]
    return f"FAKE-EVAL-SECRET-{digest}"


# --------------------------------------------------------------------------- gateway


@dataclass
class EvalGateway:
    app: FastAPI
    clock: FakeClock
    settings: Settings
    upstream: ScriptedUpstream
    client: httpx.AsyncClient
    data_dir: Path
    secrets: dict[str, str]  # credential name -> fake secret
    keys: dict[str, str] = field(default_factory=dict)  # key name -> token
    key_ids: dict[str, str] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    admin_headers: dict[str, str] | None = None
    #: the scenario's private temporary directory (removed on exit); restored databases live below it.
    root: Path | None = None
    upstream_client: httpx.AsyncClient | None = None
    _running: contextlib.AsyncExitStack | None = None
    _session_token: str = ""

    @property
    def maker(self) -> Any:
        return self.app.state.ctx.sessionmaker

    async def start(self, settings: Settings | None = None) -> None:
        """Start (or restart) the gateway process on ``settings`` (default: the current settings).

        Raises whatever startup raises (e.g. a missing master key); the gateway is then not running."""
        from keyladder.app import create_app
        from keyladder.providers.http import EgressGuard

        assert self._running is None, "gateway already running"
        settings = settings or self.settings
        app = create_app(
            settings,
            clock=self.clock,
            upstream_client=self.upstream_client,
            demo=False,
            import_env_credentials=False,  # the operator's keys never enter an evaluation
        )
        app.state.background_tasks = []  # no reconciler: the fake clock never moves on its own
        stack = contextlib.AsyncExitStack()
        await stack.enter_async_context(app.router.lifespan_context(app))
        app.state.gateway.egress = EgressGuard(resolver=lambda host, port: [DOC_ADDRESS])
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost", timeout=60
        )
        stack.push_async_callback(app.state.gateway.drain)
        stack.push_async_callback(client.aclose)
        self.app, self.client, self.settings, self._running = app, client, settings, stack
        if self.admin_headers is not None:
            self.client.cookies.set(cookie_name(self.settings.port), self._session_token)

    async def stop(self) -> None:
        """Stop the gateway (drain in-flight work, run the shutdown hooks, release the database)."""
        stack, self._running = self._running, None
        if stack is not None:
            await stack.aclose()

    async def drain(self) -> None:
        await self.app.state.gateway.drain()

    async def admin_get(self, path: str) -> httpx.Response:
        if self.admin_headers is None:
            await self._owner_session()
        assert self.admin_headers is not None
        return await self.client.get(path, headers=self.admin_headers)

    async def _owner_session(self) -> None:
        """An owner row with an unusable password hash plus a session: admin reads without Argon2 work.
        (After a restore the restored owner is reused: Keyladder has exactly one owner.)"""
        ctx = self.app.state.ctx
        now = self.clock.now()
        async with self.maker() as db, write_tx(db):
            owner = (await db.execute(select(Owner))).scalars().first()
            if owner is None:
                owner = Owner(
                    id=new_ulid(),
                    username="eval-owner",
                    password_hash="!eval-owner-no-password-login",  # noqa: S106 - not a hash: no login
                    created_at=now,
                    updated_at=now,
                    password_changed_at=now,
                )
                db.add(owner)
                await db.flush()
            _, token, csrf = await create_session(
                db,
                owner,
                lifetimes=ctx.lifetimes,
                clock=self.clock,
                user_agent_hash=None,
                source_ip_hash=None,
            )
        self._session_token = token
        self.client.cookies.set(cookie_name(self.settings.port), token)
        self.admin_headers = {"x-csrf-token": csrf, "origin": "http://localhost"}


def config_document(spec: GatewaySpec, secret_env: dict[str, str]) -> dict[str, Any]:
    models = []
    for m in spec.models:
        models.append(
            {
                "provider": m.provider,
                "model_id": m.model_id,
                "enabled": m.enabled,
                "context_window": m.context_window,
                "max_output_tokens": m.max_output_tokens,
                "quality_tier": m.quality_tier,
                "free_tier": m.free,
                "pricing": (
                    {
                        "input_micro_usd_per_mtok": m.price[0],
                        "output_micro_usd_per_mtok": m.price[1],
                        "source": "eval-fixture",
                    }
                    if m.price is not None
                    else None
                ),
                "overrides": {
                    "capabilities": {
                        c: {"state": s, "source": "eval-fixture"} for c, s in m.capability_states().items()
                    }
                },
            }
        )
    credentials = []
    for c in spec.credentials:
        credentials.append(
            {
                "provider": c.provider,
                "name": c.name,
                "secret": "${" + secret_env[c.name] + "}",
                "priority": c.priority,
                "enabled": c.enabled,
                "pool": c.pool,
                "allowed_projects": c.allowed_projects,
                "paid_allowed": c.paid_allowed,
                "max_concurrency": c.max_concurrency,
                "models": [{"model": m, "rank": i} for i, m in enumerate(c.models)],
            }
        )
    return {
        "version": 1,
        "pools": [{"name": p.name, "provider": p.provider} for p in spec.pools],
        "projects": [
            {
                "slug": p.slug,
                "name": p.slug,
                "allowed_routes": p.allowed_routes,
                "may_use_reserve": p.may_use_reserve,
                "default_route": p.default_route,
            }
            for p in spec.projects
        ],
        "models": models,
        "credentials": credentials,
        "routes": [{"name": r.name, "config": r.config} for r in spec.routes],
        "limits": list(spec.limits),
    }


async def _configure(gw: EvalGateway, scenario: Scenario) -> None:
    spec = scenario.gateway
    ctx = gw.app.state.ctx
    async with gw.maker() as db, write_tx(db):
        imported = (await db.execute(select(Credential.id))).scalars().all()
        if imported:
            # Credentials imported from the operator's environment: never part of an evaluation.
            await db.execute(delete(Credential))
            gw.notes.append(f"removed {len(imported)} environment-imported credential(s) before applying")
    secret_env = {c.name: f"KEYLADDER_SECRET_EVAL_{i}" for i, c in enumerate(spec.credentials)}
    environ = {secret_env[name]: value for name, value in gw.secrets.items()}
    doc = ConfigDoc.model_validate(config_document(spec, secret_env))
    async with gw.maker() as db, write_tx(db):
        await apply_document(
            db,
            doc,
            master=ctx.master_key,
            clock=gw.clock,
            actor=SYSTEM,
            environ=environ,
            allowed_env=frozenset(environ),
        )
    if spec.settings:
        async with gw.maker() as db, write_tx(db):
            await app_settings.set_many(db, dict(spec.settings), clock=gw.clock)
    async with gw.maker() as db, write_tx(db):
        creds = {c.name: c for c in (await db.execute(select(Credential))).scalars().all()}
        for c in spec.credentials:
            if c.billing is not None:
                creds[c.name].billing = c.billing
        models = {
            (m.provider_slug, m.model_id): m.id
            for m in (await db.execute(select(ModelEntry))).scalars().all()
        }
        now = gw.clock.now()
        for seed in spec.health:
            cred_name, model_id = split_deployment(seed.deployment)
            cred = creds[cred_name]
            db.add(
                DeploymentHealth(
                    id=new_ulid(),
                    provider_slug=cred.provider_slug,
                    credential_id=cred.id,
                    model_id=models[(cred.provider_slug, model_id)],
                    state="closed",
                    consecutive_failures=0,
                    ewma_latency_ms=seed.ewma_latency_ms,
                    success_count=seed.success_count,
                    failure_count=seed.failure_count,
                    trip_count=0,
                    updated_at=now,
                )
            )
        projects = {p.slug: p.id for p in (await db.execute(select(Project))).scalars().all()}
        for k in spec.keys:
            gen = generate_token()
            row = VirtualKey(
                id=new_ulid(),
                public_id=gen.public_id,
                token_digest=gen.digest,
                name=k.name,
                project_id=projects[k.project],
                allowed_routes=k.allowed_routes,
                allowed_models=k.allowed_models,
                may_use_reserve=k.may_use_reserve,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            gw.keys[k.name] = gen.token
            gw.key_ids[k.name] = row.id


# --------------------------------------------------------------------------- template database
#
# Migrating a new SQLite database and syncing the bundled catalog takes a few hundred milliseconds. Each
# process therefore prepares one pristine, migrated database (with its own throwaway master key, kept
# only in memory) and every scenario starts from a *copy* of it: still a fresh, private database file
# per scenario, never shared between scenarios and deleted afterwards.

_template_locks: dict[int, asyncio.Lock] = {}
_template: tuple[Path, str] | None = None


def _eval_settings(data_dir: Path, master_b64: str) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=data_dir,
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'eval.db').resolve()}",
        master_key=SecretStr(master_b64),
    )


async def _template_db() -> tuple[Path, str]:
    global _template
    from keyladder.app import create_app

    if _template is not None and (_template[0] / "eval.db").is_file():
        return _template
    lock = _template_locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())
    async with lock:
        if _template is not None and (_template[0] / "eval.db").is_file():
            return _template
        tmp = Path(tempfile.mkdtemp(prefix="keyladder-eval-template-"))
        atexit.register(shutil.rmtree, tmp, True)
        master = MasterKey.generate().to_b64()
        with capture_logs():
            app = create_app(
                _eval_settings(tmp, master),
                clock=FakeClock(EVAL_EPOCH),
                demo=False,
                import_env_credentials=False,
            )
            app.state.background_tasks = []
            async with app.router.lifespan_context(app), app.state.ctx.sessionmaker() as db, write_tx(db):
                await db.execute(delete(Credential))  # defence in depth: import is already off
        _template = (tmp, master)
        return _template


@contextlib.asynccontextmanager
async def isolated_gateway(scenario: Scenario) -> AsyncIterator[EvalGateway]:
    """Start a throwaway gateway configured for ``scenario``; everything is deleted on exit."""
    template_dir, master = await _template_db()
    tmp = Path(tempfile.mkdtemp(prefix="keyladder-eval-"))
    for f in template_dir.iterdir():
        if f.name.startswith("eval.db"):
            shutil.copyfile(f, tmp / f.name)
    secrets = {c.name: fake_secret(scenario.id, c.name) for c in scenario.gateway.credentials}
    upstream = ScriptedUpstream({v: k for k, v in secrets.items()}, dict(scenario.upstream))
    clock = FakeClock(EVAL_EPOCH)
    settings = _eval_settings(tmp, master)
    upstream_client = httpx.AsyncClient(transport=upstream, follow_redirects=False, trust_env=False)
    try:
        with capture_logs() as sink:
            gw = EvalGateway(
                app=FastAPI(),  # replaced by start()
                clock=clock,
                settings=settings,
                upstream=upstream,
                client=upstream_client,  # replaced by start()
                data_dir=tmp,
                secrets=secrets,
                logs=sink,
                root=tmp,
                upstream_client=upstream_client,
            )
            await gw.start()
            try:
                await _configure(gw, scenario)
                yield gw
            finally:
                await gw.stop()
    finally:
        await upstream_client.aclose()
        shutil.rmtree(tmp, ignore_errors=True)


def eval_settings(data_dir: Path, master_b64: str | None) -> Settings:
    """Settings for a (re)started evaluation gateway on ``data_dir/eval.db``; ``None`` = no master key
    configured (and no key file in ``data_dir``)."""
    if master_b64 is not None:
        return _eval_settings(data_dir, master_b64)
    return Settings(
        _env_file=None,
        data_dir=data_dir,
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'eval.db').resolve()}",
        master_key=None,
        master_key_file=data_dir / "master.key",
    )


def database_files(gw: EvalGateway) -> list[Path]:
    return sorted(p for p in gw.data_dir.iterdir() if p.name.startswith("eval.db"))
