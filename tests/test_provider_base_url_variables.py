"""Provider profiles with ``base_url_variables`` (Cloudflare: ``.../accounts/{account_id}/ai/v1``).

The values come from the provider's settings (``settings.account_id``, set through
``PATCH /admin/api/providers/{slug}`` or ``KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID``). Until they are
set the provider is never dispatched to, and a URL with a placeholder brace is never requested. Mock
upstream only: requests to api.cloudflare.com are answered by an in-process override.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from keyladder.clock import FakeClock
from keyladder.db.config_version import current_version
from keyladder.db.models import AuditEvent, ProviderConfig
from keyladder.runtime import open_runtime
from keyladder.services.env_import import import_env_credentials, import_env_provider_settings
from tests.conftest import make_settings
from tests.integration.harness import CAPS_TEXT, Harness, harness, model_doc

ACCOUNT = "0123456789abcdef0123456789abcdef"
EXPECTED = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/v1"
HI = {"model": "cf-text", "messages": [{"role": "user", "content": "hi"}]}


def _completion() -> dict[str, Any]:
    return {
        "id": "cf-1",
        "object": "chat.completion",
        "created": 1,
        "model": "@cf/mock/text",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }


class _Cloudflare:
    """Answers every request to api.cloudflare.com and records its URL (nothing leaves the process)."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response | None:
        if request.url.host != "api.cloudflare.com":
            return None
        self.urls.append(str(request.url))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(200, json=_completion())


DOC = {
    "projects": [{"slug": "app", "name": "App"}],
    "models": [{**model_doc("cloudflare", "@cf/mock/text", CAPS_TEXT)}],
    "credentials": [
        {
            "provider": "cloudflare",
            "name": "cf",
            "secret": "${SECRET_CF}",
            "models": [{"model": "@cf/mock/text", "rank": 0}],
        }
    ],
    "routes": [{"name": "cf-text", "config": {"version": 1, "targets": [{"provider": "cloudflare"}]}}],
}
ENV = {"SECRET_CF": "cf-FAKE-token-0123456789abcdefghij"}


async def _setup(h: Harness) -> str:
    await h.apply(DOC, environ=ENV)
    token, _ = await h.create_key("app")
    return token


async def test_missing_account_id_skips_cloudflare_and_sends_nothing(
    tmp_path: Path, setup_capture: Any
) -> None:
    cf = _Cloudflare()
    async with harness(tmp_path, override=cf) as h:
        token = await _setup(h)
        r = await h.chat(token, HI)
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "no_eligible_candidates"
        assert "provider_not_configured" in r.json()["error"]["message"]
        assert cf.urls == []  # nothing was sent, and certainly not to a URL with "{account_id}"
        trace = (await h.traces())[0]
        plan = trace.decision["plan"]
        assert plan["rejected"][0]["reasons"] == ["provider_not_configured"]
        assert any(
            "set settings.account_id" in n for n in plan["notes"] + trace.decision.get("snapshot_notes", [])
        )
        admin = await h.admin()
        listing = (await admin.get("/admin/api/providers")).json()["items"]
        cloudflare = next(p for p in listing if p["slug"] == "cloudflare")
        assert cloudflare["base_url_variables"] == ["account_id"]
        assert cloudflare["missing_variables"] == ["account_id"]
        assert cloudflare["effective_base_url"] is None
        health = (await admin.get("/admin/api/health/deployments?provider=cloudflare")).json()
        assert {i["reason"] for i in health["items"]} == {"provider_not_configured"}


async def test_account_id_renders_the_url_and_bumps_the_config_version(
    tmp_path: Path, setup_capture: Any
) -> None:
    cf = _Cloudflare()
    async with harness(tmp_path, override=cf) as h:
        token = await _setup(h)
        assert (await h.chat(token, HI)).status_code == 400  # warms the snapshot cache: not configured
        async with h.maker() as db:
            before = await current_version(db)
        admin = await h.admin()
        r = await admin.patch("/admin/api/providers/cloudflare", {"settings": {"account_id": ACCOUNT}})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["effective_base_url"] == EXPECTED and body["missing_variables"] == []
        async with h.maker() as db:
            assert await current_version(db) > before  # the cached snapshot is rebuilt on the next request
        r = await h.chat(token, HI)
        assert r.status_code == 200, r.text
        assert cf.urls == [f"{EXPECTED}/chat/completions"]
        # unsetting it again stops dispatch at once
        r = await admin.patch("/admin/api/providers/cloudflare", {"settings": {"account_id": None}})
        assert r.status_code == 200 and r.json()["missing_variables"] == ["account_id"]
        assert (await h.chat(token, HI)).status_code == 400
        assert len(cf.urls) == 1


@pytest.mark.parametrize("value", ["../x", "a/b", "evil.com#", "a" * 65, "x y", "a?b=c", 42])
async def test_invalid_values_are_refused(tmp_path: Path, setup_capture: Any, value: object) -> None:
    async with harness(tmp_path) as h:
        admin = await h.admin()
        r = await admin.patch("/admin/api/providers/cloudflare", {"settings": {"account_id": value}})
        assert r.status_code == 400, r.text
        assert r.json()["error"]["param"] == "settings.account_id"
        async with h.maker() as db:
            row = (
                await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == "cloudflare"))
            ).scalar_one_or_none()
            assert row is None or "account_id" not in (row.settings or {})


async def test_a_bad_stored_value_is_never_rendered(tmp_path: Path, setup_capture: Any) -> None:
    """Defence in depth: a value that bypassed validation (old import, manual edit) counts as missing."""
    from keyladder.db.tx import write_tx
    from keyladder.ids import new_ulid

    cf = _Cloudflare()
    async with harness(tmp_path, override=cf) as h:
        token = await _setup(h)
        async with h.maker() as db, write_tx(db):
            now = h.clock.now()
            db.add(
                ProviderConfig(
                    id=new_ulid(),
                    provider_slug="cloudflare",
                    is_custom=False,
                    enabled=True,
                    is_local=False,
                    settings={"account_id": "evil.com#"},
                    created_at=now,
                    updated_at=now,
                )
            )
        assert (await h.chat(token, HI)).status_code == 400
        assert cf.urls == []


def test_dispatch_guard_refuses_placeholders() -> None:
    from dataclasses import replace

    from keyladder.catalog.egress import EgressError
    from keyladder.catalog.registry import list_profiles
    from keyladder.services.snapshot import check_dispatch_url, resolve_provider

    profiles = {p.slug: p for p in list_profiles()}
    unconfigured = resolve_provider("cloudflare", None, profiles)
    assert unconfigured is not None and unconfigured.missing_variables == ("account_id",)
    assert "{" not in unconfigured.base_url
    with pytest.raises(EgressError) as info:
        check_dispatch_url(unconfigured, resolve=False)
    assert info.value.reason == "provider_not_configured"
    forged = replace(unconfigured, base_url=profiles["cloudflare"].base_url, missing_variables=())
    with pytest.raises(EgressError):
        check_dispatch_url(forged, resolve=False)


async def test_env_import_sets_the_variable(
    data_dir: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="keyladder.env_import")
    rt = await open_runtime(make_settings(data_dir), clock)
    try:
        async with rt.sessionmaker() as db:
            before = await current_version(db)
        env = {
            "KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID": ACCOUNT,
            "KEYLADDER_PROVIDER__CLOUDFLARE__REGION": "eu",  # not a variable of the profile
            "KEYLADDER_PROVIDER__NOPE__ACCOUNT_ID": "abc",
        }
        results = await import_env_credentials(
            rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ=env
        )
        outcomes = {r.variable: r.outcome for r in results}
        assert outcomes == {
            "KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID": "created",
            "KEYLADDER_PROVIDER__CLOUDFLARE__REGION": "invalid",
            "KEYLADDER_PROVIDER__NOPE__ACCOUNT_ID": "invalid",
        }
        async with rt.sessionmaker() as db:
            row = (
                await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == "cloudflare"))
            ).scalar_one()
            assert row.settings == {"account_id": ACCOUNT}
            assert await current_version(db) > before
            audit = (await db.execute(select(AuditEvent.action))).scalars().all()
            assert "provider.env_import" in audit
        again = await import_env_provider_settings(
            rt.sessionmaker, clock=clock, allow_update=False, environ=env
        )
        assert {r.variable: r.outcome for r in again}[
            "KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID"
        ] == "unchanged"
        changed = {"KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID": "other-account"}
        kept = await import_env_provider_settings(
            rt.sessionmaker, clock=clock, allow_update=False, environ=changed
        )
        assert [r.outcome for r in kept] == ["conflict"]
        updated = await import_env_provider_settings(
            rt.sessionmaker, clock=clock, allow_update=True, environ=changed
        )
        assert [r.outcome for r in updated] == ["updated"]
        bad = {"KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID": "../x"}
        refused = await import_env_provider_settings(
            rt.sessionmaker, clock=clock, allow_update=True, environ=bad
        )
        assert [r.outcome for r in refused] == ["invalid"]
        async with rt.sessionmaker() as db:
            row = (
                await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == "cloudflare"))
            ).scalar_one()
            assert row.settings == {"account_id": "other-account"}
    finally:
        await rt.close()
    assert "KEYLADDER_PROVIDER__CLOUDFLARE__REGION" in caplog.text


async def test_env_import_at_startup(
    tmp_path: Path, setup_capture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cf = _Cloudflare()
    monkeypatch.setenv("KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID", ACCOUNT)
    async with harness(tmp_path, override=cf) as h:
        token = await _setup(h)
        r = await h.chat(token, HI)
        assert r.status_code == 200, r.text
        assert cf.urls == [f"{EXPECTED}/chat/completions"]
        assert json.loads(r.text)["choices"][0]["message"]["content"] == "ok"
