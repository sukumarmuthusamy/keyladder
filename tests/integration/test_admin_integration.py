"""Control-plane features backed by the data plane: simulator, credential tester, model discovery, catalog
sync, demo mode."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

from keyladder.db.models import Credential, ModelEntry, Project
from keyladder.db.tx import write_tx
from keyladder.services.catalog_sync import sync_catalog
from tests.integration.harness import Harness, harness
from tests.integration.test_fallback_policy import TOOLS

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


async def _project_id(h: Harness, slug: str) -> str:
    async with h.maker() as db:
        return (await db.execute(select(Project.id).where(Project.slug == slug))).scalar_one()


async def test_simulator_matches_real_routing_and_writes_nothing(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    pid = await _project_id(h, "app")
    sim = await admin.post(
        "/admin/api/simulate", json={"project_id": pid, "model": "auto", "body": {"tools": TOOLS}}
    )
    assert sim.status_code == 200, sim.text
    out = sim.json()
    assert out["would_try"][0] == "nvidia/mock-tools via NVIDIA"
    assert any("missing_capability:tools" in line for line in out["explanation"])
    assert await h.ledger() == [] and h.upstream_requests("nvidia") == []
    real = await h.chat(h.keys["app"], {**HI, "tools": TOOLS})
    assert (
        f"{real.headers['x-keyladder-provider']}/{real.headers['x-keyladder-model']} via "
        + real.headers["x-keyladder-credential"]
        == out["would_try"][0]
    )


async def test_simulator_reports_admission_denials(ladder: Harness) -> None:
    h = ladder
    await h.apply(
        {
            "limits": [
                {
                    "name": "no-gemini",
                    "scope_type": "provider",
                    "scope": "gemini",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 0,
                }
            ]
        }
    )
    admin = await h.admin()
    pid = await _project_id(h, "app")
    out = (await admin.post("/admin/api/simulate", json={"project_id": pid, "model": "auto"})).json()
    first = out["admission"][0]
    assert first["admitted"] is False and first["denial"]["limit_name"] == "no-gemini"
    assert out["would_try"][0] == "nvidia/mock-text via NVIDIA"
    real = await h.chat(h.keys["app"], HI)
    assert real.headers["x-keyladder-credential"] == "NVIDIA"
    trace = await h.trace(real.headers["x-request-id"])
    assert [d["limit_name"] for d in trace.decision["admission_denials"]] == ["no-gemini", "no-gemini"]
    assert h.upstream_requests("gemini") == []


async def test_credential_tester_uses_adapter_and_quarantines_on_auth_failure(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    cid = await h.credential_id("gemini", "Gemini-Primary")
    ok = await admin.post(f"/admin/api/credentials/{cid}/test", json={})
    assert ok.status_code == 200 and ok.json()["status"] == "ok", ok.text
    assert ok.json()["credential"]["health_state"] == "healthy"
    assert h.upstream_requests("gemini", "/models")  # a model listing, not an inference call
    assert h.upstream_requests("gemini") == []

    def deny(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                401, json={"error": {"message": "API key not valid", "code": "invalid_api_key"}}
            )
        return None

    h.router.override = deny
    bad = (await admin.post(f"/admin/api/credentials/{cid}/test", json={})).json()
    assert bad["status"] == "failed" and bad["error_class"] == "auth_failed"
    assert bad["credential"]["health_state"] == "quarantined"
    r = await h.chat(h.keys["app"], HI)
    assert r.headers["x-keyladder-credential"] == "Gemini-Secondary"
    h.router.override = None
    again = (await admin.post(f"/admin/api/credentials/{cid}/test", json={})).json()
    assert again["status"] == "ok" and again["credential"]["health_state"] == "healthy"
    assert (await h.chat(h.keys["app"], HI)).headers["x-keyladder-credential"] == "Gemini-Primary"


async def test_credential_tester_reports_network_errors(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    cid = await h.credential_id("gemini", "Gemini-Primary")

    def unreachable(request: httpx.Request) -> httpx.Response | None:
        raise httpx.ConnectError("connection refused", request=request)

    h.router.override = unreachable
    out = (await admin.post(f"/admin/api/credentials/{cid}/test", json={})).json()
    assert out["status"] == "failed" and "network" in out["detail"]
    assert out["credential"]["health_state"] != "quarantined"


async def test_discover_models_adds_unknown_capability_models(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    cid = await h.credential_id("gemini", "Gemini-Primary")
    r = await admin.post(f"/admin/api/credentials/{cid}/discover-models")
    assert r.status_code == 200, r.text
    out = r.json()
    assert "mock-text" in out["existing"] and "mock-json" in out["added"]
    async with h.maker() as db:
        row = (
            await db.execute(
                select(ModelEntry).where(
                    ModelEntry.provider_slug == "gemini", ModelEntry.model_id == "mock-json"
                )
            )
        ).scalar_one()
    assert row.origin == "discovered" and row.free_tier is None and row.pricing is None
    assert row.capabilities["chat"]["state"] == "inferred" and "tools" not in row.capabilities
    # Explicit credential_models rows restrict: the primary does not serve the new model.
    r = await h.chat(h.keys["app"], {**HI, "model": "gemini/mock-json"})
    # ... so the model is known but not served (fresh-eyes review m15), and the message says why.
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_served"
    assert "no gemini credential is assigned this model" in r.json()["error"]["message"]
    # A credential without explicit rows serves every enabled model of its provider, but a discovered
    # model is paid-with-unknown-price until the owner says otherwise: never routed.
    await h.apply(
        {"credentials": [{"provider": "gemini", "name": "Gemini-All", "secret": "${SECRET_GEMINI_PRIMARY}"}]}
    )
    r = await h.chat(h.keys["app"], {**HI, "model": "gemini/mock-json"})
    assert r.status_code == 400 and "price_unknown" in r.json()["error"]["message"]
    assert h.upstream_requests("gemini") == []


async def test_catalog_sync_preserves_owner_overrides(h: Harness) -> None:
    async with h.maker() as db, write_tx(db):
        row = (
            await db.execute(
                select(ModelEntry).where(
                    ModelEntry.provider_slug == "mock", ModelEntry.model_id == "mock-text"
                )
            )
        ).scalar_one()
        assert row.origin == "catalog" and row.catalog_version
        row.enabled = False
        row.quality_tier = 5
        row.overrides = {"context_window": 1234}
        row.context_window = 1
    async with h.maker() as db, write_tx(db):
        await sync_catalog(db, clock=h.clock)
    async with h.maker() as db:
        row = (
            await db.execute(
                select(ModelEntry).where(
                    ModelEntry.provider_slug == "mock", ModelEntry.model_id == "mock-text"
                )
            )
        ).scalar_one()
    assert row.enabled is False and row.quality_tier == 5 and row.overrides == {"context_window": 1234}
    assert row.context_window == 32768  # descriptive column restored from the catalog


async def test_demo_mode_seeds_routes_and_removes(data_dir: Path, setup_capture: Any) -> None:
    async with harness(data_dir, demo=True) as h:
        token, _ = await h.create_key("demo")
        r = await h.chat(token, {"model": "demo", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text
        assert r.headers["x-keyladder-credential"] == "DEMO-mock-primary"
        r = await h.chat(
            token, {"model": "default", "messages": [{"role": "user", "content": "x"}], "tools": TOOLS}
        )
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "tool_calls"
        # the backup on the second mock provider takes over when both pooled credentials are disabled
        await h.set_credential("mock", "DEMO-mock-primary", enabled=False)
        await h.set_credential("mock", "DEMO-mock-secondary", enabled=False)
        r = await h.chat(token, {"model": "demo", "messages": [{"role": "user", "content": "hi"}]})
        assert r.headers["x-keyladder-provider"] == "demo-mock-b"
        admin = await h.admin()
        gone = await admin.delete("/admin/api/demo")
        assert gone.status_code == 200 and gone.json()["removed"]["credentials"] == 3
        async with h.maker() as db:
            assert (
                await db.execute(select(Credential).where(Credential.name.startswith("DEMO-")))
            ).first() is None
        assert len(await h.ledger()) == 3  # usage history is kept
        assert (await h.chat(token, {"model": "demo", "messages": []})).status_code == 401  # key removed too
