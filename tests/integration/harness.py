"""Integration harness: the real gateway app + per-provider mock upstreams over in-memory transports.

* Every upstream call made by the gateway's adapters goes through :class:`UpstreamRouter`, an httpx
  transport that maps the request host to a dedicated mock upstream app (one per provider host) and rewrites
  the provider-specific path prefix (e.g. ``/v1beta/openai``) to the mock's ``/v1``. No sockets are opened.
* Clients (the real ``openai`` and ``anthropic`` SDKs, or plain httpx) talk to the gateway through
  ``ASGITransport``. The anthropic SDK in this lockfile is built on ``httpx2``.
* Configuration is seeded with ``config_io.apply_document`` (the same code ``keyladder apply`` uses).
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import httpx2
from fastapi import FastAPI
from sqlalchemy import select

from keyladder.clock import FakeClock
from keyladder.db.models import (
    Credential,
    ModelEntry,
    Project,
    RequestAttempt,
    RequestTrace,
    UsageEntry,
    VirtualKey,
)
from keyladder.db.tx import write_tx
from keyladder.ids import new_ulid
from keyladder.mock_upstream.server import MockConfig
from keyladder.mock_upstream.server import create_app as create_mock_app
from keyladder.security.virtual_keys import generate_token
from keyladder.services.audit import SYSTEM
from keyladder.services.config_io import ConfigDoc, apply_document
from keyladder.settings import Settings

PROVIDER_HOSTS = {
    "gemini": "generativelanguage.googleapis.com",
    "nvidia": "integrate.api.nvidia.com",
    "openrouter": "openrouter.ai",
    "groq": "api.groq.com",
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "mock": "127.0.0.1",
}

FAKE_SECRETS = {
    "SECRET_GEMINI_PRIMARY": "AIzaFAKEgeminiPRIMARY0000000000000000001",
    "SECRET_GEMINI_SECONDARY": "AIzaFAKEgeminiSECONDARY00000000000000002",
    "SECRET_NVIDIA": "nvapi-FAKE-nvidia-secret-0000000000000003",
    "SECRET_OPENROUTER": "sk-or-v1-FAKEopenroutersecret000000000004",
    "SECRET_GROQ": "gsk_FAKEgroqsecret00000000000000000005",
    "SECRET_OPENAI": "sk-proj-FAKEopenaisecret0000000000000006",
    "SECRET_MOCK_A": "mock-FAKE-secret-aaaaaaaaaaaaaaaa-0007",
    "SECRET_MOCK_B": "mock-FAKE-secret-bbbbbbbbbbbbbbbb-0008",
    "SECRET_MOCK_C": "mock-FAKE-secret-cccccccccccccccc-0009",
}

D = "documented"
X = "unsupported"
CAPS_TEXT = {"chat": D, "streaming": D, "tools": X, "tool_choice": X, "json_object": X, "json_schema": X}
CAPS_TOOLS = {"chat": D, "streaming": D, "tools": D, "tool_choice": D, "parallel_tools": D, "json_object": X}
CAPS_JSON = {"chat": D, "streaming": D, "tools": X, "json_object": D, "json_schema": D}
CAPS_ALL = {
    "chat": D,
    "streaming": D,
    "tools": D,
    "tool_choice": D,
    "parallel_tools": D,
    "json_object": D,
    "json_schema": D,
}
CAPS_EMBED = {"chat": X, "streaming": X, "embeddings": D}


def caps(states: dict[str, str]) -> dict[str, Any]:
    return {k: {"state": v, "source": "test"} for k, v in states.items()}


def model_doc(
    provider: str,
    model_id: str,
    states: dict[str, str],
    *,
    free: bool | None = True,
    pricing: tuple[int, int] | None = (0, 0),
    context_window: int = 32768,
    max_output_tokens: int = 4096,
) -> dict[str, Any]:
    return {
        "provider": provider,
        "model_id": model_id,
        "context_window": context_window,
        "max_output_tokens": max_output_tokens,
        "free_tier": free,
        "pricing": (
            {
                "input_micro_usd_per_mtok": pricing[0],
                "output_micro_usd_per_mtok": pricing[1],
                "source": "test",
            }
            if pricing is not None
            else None
        ),
        "overrides": {"capabilities": caps(states)},
    }


def _rewrite_path(path: str) -> str:
    for suffix in ("/chat/completions", "/messages", "/models", "/embeddings", "/key"):
        idx = path.find(suffix)
        if idx != -1:
            return "/v1" + path[idx:]
    return path


class UpstreamRouter(httpx.AsyncBaseTransport):
    """Host → mock upstream app (an independent instance per provider host)."""

    def __init__(
        self, mocks: dict[str, FastAPI], *, override: Callable[[httpx.Request], Any] | None = None
    ) -> None:
        self.mocks = mocks
        self.transports = {h: httpx.ASGITransport(app=a) for h, a in mocks.items()}
        self.override = override
        self.seen_auth: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.override is not None:
            maybe = self.override(request)
            result = await maybe if hasattr(maybe, "__await__") else maybe
            if result is not None:
                assert isinstance(result, httpx.Response)
                return result
        host = request.url.host
        transport = self.transports.get(host)
        if transport is None:
            raise httpx.ConnectError(f"no mock upstream for host {host}", request=request)
        url = request.url.copy_with(path=_rewrite_path(request.url.path))
        forwarded = httpx.Request(request.method, url, headers=request.headers, content=await request.aread())
        return await transport.handle_async_request(forwarded)


@dataclass
class Harness:
    app: FastAPI
    clock: FakeClock
    settings: Settings
    mocks: dict[str, FastAPI]
    router: UpstreamRouter
    client: httpx.AsyncClient
    keys: dict[str, str] = field(default_factory=dict)

    @property
    def ctx(self) -> Any:
        return self.app.state.ctx

    @property
    def maker(self) -> Any:
        return self.app.state.ctx.sessionmaker

    # ---------------------------------------------------------------- configuration

    async def apply(self, doc: dict[str, Any], environ: dict[str, str] | None = None) -> None:
        parsed = ConfigDoc.model_validate({"version": 1, **doc})
        async with self.maker() as db, write_tx(db):
            await apply_document(
                db,
                parsed,
                master=self.ctx.master_key,
                clock=self.clock,
                actor=SYSTEM,
                environ={**FAKE_SECRETS, **(environ or {})},
                allowed_env=frozenset({**FAKE_SECRETS, **(environ or {})}),
            )

    async def create_key(
        self,
        project_slug: str,
        *,
        name: str = "k",
        allowed_routes: list[str] | None = None,
        allowed_models: list[str] | None = None,
        may_use_reserve: bool = False,
        expires_at: datetime | None = None,
    ) -> tuple[str, str]:
        gen = generate_token()
        async with self.maker() as db, write_tx(db):
            project = (await db.execute(select(Project).where(Project.slug == project_slug))).scalar_one()
            now = self.clock.now()
            row = VirtualKey(
                id=new_ulid(),
                public_id=gen.public_id,
                token_digest=gen.digest,
                name=name,
                project_id=project.id,
                allowed_routes=allowed_routes,
                allowed_models=allowed_models,
                may_use_reserve=may_use_reserve,
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
        return gen.token, row.id

    async def credential_id(self, provider: str, name: str) -> str:
        async with self.maker() as db:
            return (
                await db.execute(
                    select(Credential.id).where(Credential.provider_slug == provider, Credential.name == name)
                )
            ).scalar_one()

    async def model_row_id(self, provider: str, model_id: str) -> str:
        async with self.maker() as db:
            return (
                await db.execute(
                    select(ModelEntry.id).where(
                        ModelEntry.provider_slug == provider, ModelEntry.model_id == model_id
                    )
                )
            ).scalar_one()

    async def set_credential(self, provider: str, name: str, **values: Any) -> None:
        async with self.maker() as db, write_tx(db):
            row = (
                await db.execute(
                    select(Credential).where(Credential.provider_slug == provider, Credential.name == name)
                )
            ).scalar_one()
            for k, v in values.items():
                setattr(row, k, v)

    async def set_settings(self, **values: Any) -> None:
        from keyladder.services import app_settings

        async with self.maker() as db, write_tx(db):
            await app_settings.set_many(db, values, clock=self.clock)

    # ---------------------------------------------------------------- inspection

    async def ledger(self) -> list[UsageEntry]:
        async with self.maker() as db:
            return list(
                (
                    await db.execute(select(UsageEntry).order_by(UsageEntry.created_at, UsageEntry.id))
                ).scalars()
            )

    async def traces(self) -> list[RequestTrace]:
        async with self.maker() as db:
            return list((await db.execute(select(RequestTrace).order_by(RequestTrace.id))).scalars())

    async def trace(self, request_id: str) -> RequestTrace:
        async with self.maker() as db:
            row = await db.get(RequestTrace, request_id)
            assert row is not None, f"no trace {request_id}"
            return row

    async def attempts(self, request_id: str) -> list[RequestAttempt]:
        async with self.maker() as db:
            return list(
                (
                    await db.execute(
                        select(RequestAttempt)
                        .where(RequestAttempt.request_id == request_id)
                        .order_by(RequestAttempt.ordinal)
                    )
                ).scalars()
            )

    def upstream_requests(
        self, provider: str, path_suffix: str = "/chat/completions"
    ) -> list[dict[str, Any]]:
        app = self.mocks[PROVIDER_HOSTS[provider]]
        return [r for r in app.state.mock_state.requests if r["path"].endswith(path_suffix)]

    def reset_upstreams(self) -> None:
        for app in self.mocks.values():
            app.state.mock_state.requests.clear()
            app.state.mock_state.scenarios.clear()

    def queue(self, provider: str, model: str, *steps: dict[str, Any]) -> None:
        from collections import deque

        from keyladder.mock_upstream.server import ScenarioStep

        state = self.mocks[PROVIDER_HOSTS[provider]].state.mock_state
        q = state.scenarios.setdefault(model, deque())
        for raw in steps:
            q.append(
                ScenarioStep(
                    behavior=raw.get("behavior"),
                    status=raw.get("status"),
                    json_body=raw.get("json"),
                    headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
                    delay_ms=int(raw.get("delay_ms") or 0),
                )
            )

    # ---------------------------------------------------------------- clients

    async def chat(
        self, token: str, body: dict[str, Any], headers: dict[str, str] | None = None
    ) -> httpx.Response:
        return await self.client.post(
            "/v1/chat/completions", json=body, headers={"authorization": f"Bearer {token}", **(headers or {})}
        )

    def openai(self, token: str) -> Any:
        import openai

        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://localhost")
        return openai.AsyncOpenAI(
            api_key=token, base_url="http://localhost/v1", http_client=http, max_retries=0
        )

    def anthropic(self, token: str) -> Any:
        import anthropic

        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url="http://localhost")
        return anthropic.AsyncAnthropic(
            api_key=token, base_url="http://localhost", http_client=http, max_retries=0
        )

    async def drain(self) -> None:
        await self.app.state.gateway.drain()

    async def admin(self) -> AsyncAdmin:
        """Complete owner setup through the API and return a signed-in admin client (same transport)."""
        from datetime import timedelta

        from keyladder.services import owner as owner_svc

        async with self.maker() as db, write_tx(db):
            token = await owner_svc.issue_setup_token(
                db, purpose="initial", clock=self.clock, ttl=timedelta(hours=1)
            )
        r = await self.client.post(
            "/admin/api/setup",
            json={"token": token, "username": "owner", "password": "correct horse battery staple"},
            headers={"origin": "http://localhost"},
        )
        assert r.status_code == 201, r.text
        return AsyncAdmin(self.client, r.json()["csrf_token"])


@dataclass
class AsyncAdmin:
    client: httpx.AsyncClient
    csrf: str

    def _headers(self) -> dict[str, str]:
        return {"origin": "http://localhost", "x-csrf-token": self.csrf}

    async def get(self, path: str) -> httpx.Response:
        return await self.client.get(path, headers=self._headers())

    async def post(self, path: str, json: Any = None) -> httpx.Response:
        return await self.client.post(path, json=json, headers=self._headers())

    async def patch(self, path: str, json: Any = None) -> httpx.Response:
        return await self.client.patch(path, json=json, headers=self._headers())

    async def delete(self, path: str) -> httpx.Response:
        return await self.client.delete(path, headers=self._headers())


def mock_hosts(config: MockConfig | None = None) -> dict[str, FastAPI]:
    return {
        host: create_mock_app(config or MockConfig(slow_ms=50, timeout_ms=3000))
        for host in set(PROVIDER_HOSTS.values())
    }


@contextlib.asynccontextmanager
async def harness(
    data_dir: Path,
    *,
    database_url: str | None = None,
    mock_config: MockConfig | None = None,
    override: Callable[[httpx.Request], Any] | None = None,
    demo: bool = False,
) -> AsyncIterator[Harness]:
    from keyladder.app import create_app

    overrides: dict[str, Any] = {"data_dir": data_dir}
    if database_url:
        overrides["database_url"] = database_url
    settings = Settings(_env_file=None, **overrides)  # type: ignore[call-arg]
    clock = FakeClock()
    mocks = mock_hosts(mock_config)
    router = UpstreamRouter(mocks, override=override)
    upstream = httpx.AsyncClient(transport=router, follow_redirects=False, trust_env=False)
    # demo mode uses the app's own in-process demo transport instead of the test router
    app = create_app(settings, clock=clock, upstream_client=None if demo else upstream, demo=demo)
    app.state.reconcile_interval_s = 3600.0
    async with app.router.lifespan_context(app):
        from keyladder.providers.http import EgressGuard

        # Public provider hosts "resolve" to a public documentation address; no DNS lookups happen.
        app.state.gateway.egress = EgressGuard(resolver=lambda host, port: ["93.184.216.34"])
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost", timeout=60
        )
        try:
            yield Harness(app, clock, settings, mocks, router, client)
        finally:
            await client.aclose()
            await app.state.gateway.drain()
    await upstream.aclose()


def body_text(resp: httpx.Response) -> str:
    return resp.text


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str)
