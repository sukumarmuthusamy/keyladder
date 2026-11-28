"""Demo mode: try Keyladder without any provider account.

``keyladder serve --demo`` (or ``KEYLADDER_DEMO=1``):

* mounts the bundled mock upstream in-process at ``/_demo/mock`` (loopback clients only), and routes the
  gateway's own upstream calls for loopback ``/_demo/mock/...`` URLs straight to it in memory (no socket);
* seeds, idempotently and clearly labelled ``DEMO``, a configuration that exercises the main features:

  - provider ``mock`` (bundled profile, base URL overridden to the in-process mock) and a second custom
    provider ``demo-mock-b`` (also the mock, so a ladder spans two providers);
  - three credentials with obviously fake secrets and a priority ladder:
    ``mock/DEMO-mock-primary`` (1) → ``mock/DEMO-mock-secondary`` (2) → ``demo-mock-b/DEMO-backup`` (3);
    primary and secondary share the quota pool ``DEMO-mock-pool``;
  - mock models with capabilities (``mock-tools`` answers text and tool calls, ``mock-json`` structured
    output, ``mock-embed`` embeddings);
  - project ``demo`` and route ``demo`` (strategy priority);
  - limits: pool ``500 requests/day`` with a protected reserve of 50, project ``60 requests/minute``, and a
    concurrency cap of 4 on the backup credential.

No virtual key is created (keys are secrets: create one in the dashboard or with
``POST /admin/api/keys``). Remove everything with ``keyladder demo --remove`` or
``DELETE /admin/api/demo``; usage history and traces are kept.
"""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp, Receive, Scope, Send

from keyladder.clock import Clock
from keyladder.db.models import (
    AppSetting,
    Credential,
    Limit,
    ModelEntry,
    Project,
    ProviderConfig,
    QuotaPool,
    Route,
    VirtualKey,
)
from keyladder.security.crypto import MasterKey
from keyladder.services.audit import Actor, record_audit
from keyladder.services.config_io import ConfigDoc, apply_document
from keyladder.settings import is_loopback_host

DEMO_PATH = "/_demo/mock"
DEMO_PROVIDER_B = "demo-mock-b"
DEMO_PROJECT = "demo"
DEMO_ROUTE = "demo"
DEMO_POOL = "DEMO-mock-pool"
#: obviously fake secrets (the mock accepts any non-empty key).
DEMO_SECRETS = {
    "KEYLADDER_SECRET_DEMO_FAKE_1": "demo-fake-secret-primary-NOT-A-REAL-KEY",
    "KEYLADDER_SECRET_DEMO_FAKE_2": "demo-fake-secret-secondary-NOT-A-REAL-KEY",
    "KEYLADDER_SECRET_DEMO_FAKE_3": "demo-fake-secret-backup-NOT-A-REAL-KEY",
}


def demo_base_url(port: int) -> str:
    return f"http://127.0.0.1:{port}{DEMO_PATH}/v1"


class LoopbackOnly:
    """ASGI wrapper that serves only loopback clients (the demo mock is never exposed remotely)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        client = scope.get("client")
        host = client[0] if client else None
        if scope["type"] == "http" and not (host and (is_loopback_host(host) or host == "testclient")):
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await self.app(scope, receive, send)


class DemoUpstreamTransport(httpx.AsyncBaseTransport):
    """Sends loopback ``/_demo/mock/...`` requests to the in-process mock; everything else to ``inner``."""

    def __init__(self, mock_app: ASGIApp, inner: httpx.AsyncBaseTransport) -> None:
        self._mock = httpx.ASGITransport(app=mock_app)
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        path = request.url.path
        if is_loopback_host(host) and (path == DEMO_PATH or path.startswith(DEMO_PATH + "/")):
            url = request.url.copy_with(path=path[len(DEMO_PATH) :] or "/")
            forwarded = httpx.Request(
                request.method, url, headers=request.headers, content=await request.aread()
            )
            return await self._mock.handle_async_request(forwarded)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _caps(**states: str) -> dict[str, Any]:
    return {name: {"state": state, "source": "demo:mock"} for name, state in states.items()}


def demo_document(port: int) -> dict[str, Any]:
    base = demo_base_url(port)
    zero = {"input_micro_usd_per_mtok": 0, "output_micro_usd_per_mtok": 0, "source": "demo:mock"}
    text_tools = _caps(
        chat="documented",
        streaming="documented",
        tools="documented",
        tool_choice="documented",
        parallel_tools="documented",
        json_object="unsupported",
        json_schema="unsupported",
        vision="unsupported",
        reasoning="unsupported",
        embeddings="unsupported",
    )
    json_caps = _caps(
        chat="documented",
        streaming="documented",
        tools="unsupported",
        json_object="documented",
        json_schema="documented",
        embeddings="unsupported",
    )
    b_models = [
        {
            "provider": DEMO_PROVIDER_B,
            "model_id": model_id,
            "display_name": f"DEMO {model_id}",
            "context_window": 32768,
            "max_output_tokens": 4096,
            "free_tier": True,
            "pricing": zero,
            "quality_tier": 1,
            "overrides": {"capabilities": caps},
        }
        for model_id, caps in (("mock-tools", text_tools), ("mock-json", json_caps))
    ]
    mock_models = [
        {"model": "mock-tools", "rank": 0},
        {"model": "mock-json", "rank": 1},
        {"model": "mock-embed", "rank": 2},
    ]
    return {
        "version": 1,
        "providers": [
            {"slug": "mock", "settings": {"base_url": base, "demo": True}},
            {
                "slug": DEMO_PROVIDER_B,
                "custom": True,
                "display_name": "DEMO mock provider B",
                "base_url": base,
                "is_local": True,
                "settings": {"demo": True},
            },
        ],
        "pools": [
            {
                "name": DEMO_POOL,
                "provider": "mock",
                "description": "DEMO: primary and secondary share one quota",
            }
        ],
        "projects": [
            {
                "slug": DEMO_PROJECT,
                "name": "DEMO project",
                "description": "DEMO: created by keyladder serve --demo",
                "default_route": DEMO_ROUTE,
            }
        ],
        "models": b_models,
        "credentials": [
            {
                "provider": "mock",
                "name": "DEMO-mock-primary",
                "secret": "${KEYLADDER_SECRET_DEMO_FAKE_1}",
                "priority": 1,
                "pool": DEMO_POOL,
                "models": mock_models,
                "rotation_note": "DEMO: fake secret",
            },
            {
                "provider": "mock",
                "name": "DEMO-mock-secondary",
                "secret": "${KEYLADDER_SECRET_DEMO_FAKE_2}",
                "priority": 2,
                "pool": DEMO_POOL,
                "models": mock_models,
                "rotation_note": "DEMO: fake secret",
            },
            {
                "provider": DEMO_PROVIDER_B,
                "name": "DEMO-backup",
                "secret": "${KEYLADDER_SECRET_DEMO_FAKE_3}",
                "priority": 3,
                "models": [{"model": "mock-tools", "rank": 0}, {"model": "mock-json", "rank": 1}],
                "rotation_note": "DEMO: fake secret",
            },
        ],
        "routes": [
            {
                "name": DEMO_ROUTE,
                "description": "DEMO: priority ladder across two mock providers",
                "config": {
                    "version": 1,
                    "description": "DEMO ladder",
                    "strategy": "priority",
                    "targets": [{"provider": "mock"}, {"provider": DEMO_PROVIDER_B}],
                    "max_attempts": 3,
                },
            }
        ],
        "limits": [
            {
                "name": "DEMO-pool-daily",
                "description": "DEMO: 500 requests/day shared by the pool, 50 protected",
                "scope_type": "pool",
                "scope": DEMO_POOL,
                "metric": "requests",
                "window_kind": "day",
                "cap": 500,
                "reserve": 50,
            },
            {
                "name": "DEMO-project-minute",
                "description": "DEMO: 60 requests/minute for the demo project",
                "scope_type": "project",
                "scope": DEMO_PROJECT,
                "metric": "requests",
                "window_kind": "minute",
                "cap": 60,
            },
            {
                "name": "DEMO-backup-concurrency",
                "description": "DEMO: at most 4 in-flight requests on the backup credential",
                "scope_type": "credential",
                "scope": f"{DEMO_PROVIDER_B}/DEMO-backup",
                "metric": "concurrent",
                "window_kind": "none",
                "cap": 4,
            },
        ],
    }


DEMO_RECORD_KEY = "_demo_objects"  # app_settings row (not an operational setting; ignored by get_all)
_KINDS: dict[str, Any] = {
    "limit": Limit,
    "route": Route,
    "credential": Credential,
    "pool": QuotaPool,
    "project": Project,
    "model": ModelEntry,
    "provider": ProviderConfig,
}
# Deletion order: dependents first.
_DELETE_ORDER = ("limit", "route", "credential", "pool", "project", "model", "provider")


async def _lookup(db: AsyncSession, kind: str, name: str) -> Any:
    """Resolve a plan entry (natural key) to its row."""
    if kind == "project":
        stmt: Any = select(Project).where(Project.slug == name)
    elif kind == "pool":
        stmt = select(QuotaPool).where(QuotaPool.name == name)
    elif kind == "route":
        stmt = select(Route).where(Route.name == name)
    elif kind == "limit":
        stmt = select(Limit).where(Limit.name == name)
    elif kind == "provider":
        stmt = select(ProviderConfig).where(ProviderConfig.provider_slug == name)
    elif kind in ("credential", "model"):
        provider, _, rest = name.partition("/")
        if kind == "credential":
            stmt = select(Credential).where(Credential.provider_slug == provider, Credential.name == rest)
        else:
            stmt = select(ModelEntry).where(ModelEntry.provider_slug == provider, ModelEntry.model_id == rest)
    else:
        return None
    return (await db.execute(stmt)).scalar_one_or_none()


def _matches_seed(kind: str, row: Any, doc: dict[str, Any]) -> bool:
    """Legacy adoption (seeds made before ids were recorded): only an object identical in its natural key
    *and* its seed-written DEMO description/note counts. Never a name prefix."""
    if kind == "limit":
        return any(
            d["name"] == row.name and d.get("description") == row.description for d in doc.get("limits", [])
        )
    if kind == "route":
        return any(
            d["name"] == row.name and d.get("description") == row.description for d in doc.get("routes", [])
        )
    if kind == "pool":
        return any(
            d["name"] == row.name and d.get("description") == row.description for d in doc.get("pools", [])
        )
    if kind == "project":
        return any(
            d["slug"] == row.slug and d.get("description") == row.description for d in doc.get("projects", [])
        )
    if kind == "credential":
        return any(
            d["provider"] == row.provider_slug
            and d["name"] == row.name
            and d.get("rotation_note") == row.rotation_note
            for d in doc.get("credentials", [])
        )
    if kind == "model":
        return row.origin == "manual" and any(
            d["provider"] == row.provider_slug
            and d["model_id"] == row.model_id
            and d.get("display_name") == row.display_name
            for d in doc.get("models", [])
        )
    if kind == "provider":
        return bool((row.settings or {}).get("demo") is True) or (
            row.is_custom
            and any(
                d["slug"] == row.provider_slug and d.get("display_name") == row.display_name
                for d in doc.get("providers", [])
            )
        )
    return False


def _natural_keys(doc: dict[str, Any]) -> list[tuple[str, str]]:
    keys: list[tuple[str, str]] = [("provider", d["slug"]) for d in doc.get("providers", [])]
    keys += [("pool", d["name"]) for d in doc.get("pools", [])]
    keys += [("project", d["slug"]) for d in doc.get("projects", [])]
    keys += [("model", f"{d['provider']}/{d['model_id']}") for d in doc.get("models", [])]
    keys += [("credential", f"{d['provider']}/{d['name']}") for d in doc.get("credentials", [])]
    keys += [("route", d["name"]) for d in doc.get("routes", [])]
    keys += [("limit", d["name"]) for d in doc.get("limits", [])]
    return keys


async def _read_record(db: AsyncSession) -> dict[str, list[str]]:
    row = await db.get(AppSetting, DEMO_RECORD_KEY)
    value = row.value if row is not None else None
    if not isinstance(value, dict):
        return {}
    return {k: [str(i) for i in v] for k, v in value.items() if k in _KINDS and isinstance(v, list)}


async def _write_record(db: AsyncSession, record: dict[str, list[str]], clock: Clock) -> None:
    row = await db.get(AppSetting, DEMO_RECORD_KEY)
    value = {k: sorted(set(v)) for k, v in record.items() if v}
    if row is None:
        db.add(AppSetting(key=DEMO_RECORD_KEY, value=value, updated_at=clock.now()))
    else:
        row.value = value
        row.updated_at = clock.now()
    await db.flush()


async def seed_demo(db: AsyncSession, *, master: MasterKey, clock: Clock, port: int, actor: Actor) -> int:
    """Apply the demo document (idempotent; call inside a write transaction). Returns the change count.

    The ids of objects the seed *creates* are recorded (``app_settings._demo_objects``), so removal deletes
    exactly those and never an owner object that merely has a similar name (review N7)."""
    raw = demo_document(port)
    doc = ConfigDoc.model_validate(raw)
    adopted: list[tuple[str, str]] = []
    if await db.get(AppSetting, DEMO_RECORD_KEY) is None:
        # Legacy seed (before ids were recorded): judge rows on their state *before* this apply, so an
        # owner object at a demo natural key is never rewritten into a "match" and then adopted.
        for kind, name in _natural_keys(raw):
            row = await _lookup(db, kind, name)
            if row is not None and _matches_seed(kind, row, raw):
                adopted.append((kind, str(row.id)))
    result = await apply_document(db, doc, master=master, clock=clock, actor=actor, environ=DEMO_SECRETS)
    record = await _read_record(db)
    for kind, ident in adopted:
        record.setdefault(kind, []).append(ident)
    for change in result.changes:
        if change.kind not in _KINDS or change.action != "create":
            continue
        row = await _lookup(db, change.kind, change.name)
        if row is not None:
            record.setdefault(change.kind, []).append(str(row.id))
    await _write_record(db, record, clock)
    return sum(1 for c in result.changes if c.action != "unchanged")


async def remove_demo(db: AsyncSession, *, clock: Clock, actor: Actor) -> dict[str, int]:
    """Delete exactly the objects the demo seed created (call inside a write transaction). Usage history and
    traces are kept; owner objects are never matched by name."""
    record = await _read_record(db)
    counts: dict[str, int] = {}
    names: dict[str, list[str]] = {}
    for kind in _DELETE_ORDER:
        model = _KINDS[kind]
        ids = record.get(kind, [])
        rows = list((await db.execute(select(model).where(model.id.in_(ids)))).scalars()) if ids else []
        if kind == "project" and rows:
            await db.execute(delete(VirtualKey).where(VirtualKey.project_id.in_([r.id for r in rows])))
        for row in rows:
            await db.delete(row)
        counts[f"{kind}s"] = len(rows)
        names[f"{kind}s"] = sorted(_label(kind, r) for r in rows)
    await db.flush()
    await _write_record(db, {}, clock)
    await record_audit(
        db, actor, "demo.remove", "demo", None, clock=clock, details={"removed": counts, "names": names}
    )
    return counts


def _label(kind: str, row: Any) -> str:
    if kind == "credential":
        return f"{row.provider_slug}/{row.name}"
    if kind == "model":
        return f"{row.provider_slug}/{row.model_id}"
    if kind == "provider":
        return str(row.provider_slug)
    if kind == "project":
        return str(row.slug)
    return str(row.name)


def mount_demo_upstream(app: FastAPI, mock_app: ASGIApp) -> None:
    app.mount(DEMO_PATH, LoopbackOnly(mock_app), name="demo-mock-upstream")
