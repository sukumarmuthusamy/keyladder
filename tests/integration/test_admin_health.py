"""GET /admin/api/health/deployments: per-deployment health for the dashboard."""

from __future__ import annotations

import json
from datetime import timedelta

from tests.integration.harness import FAKE_SECRETS, Harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def _by(items: list[dict], cred: str, model: str = "mock-text") -> dict:  # type: ignore[type-arg]
    return next(i for i in items if i["credential_name"] == cred and i["model_id"] == model)


async def test_health_endpoint_reports_states_and_reasons(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    # Primary: rate limited (deployment cooldown, provider-reported headers stored)
    h.queue("gemini", "mock-text", {"behavior": "mock-429"})
    assert (await h.chat(h.keys["app"], HI)).status_code == 200
    # NVIDIA: auth failure -> quarantined
    await h.set_credential("gemini", "Gemini-Primary", enabled=True)
    await h.set_credential("gemini", "Gemini-Secondary", enabled=False)
    h.queue("nvidia", "mock-text", {"behavior": "mock-401"})
    h.clock.advance(timedelta(seconds=1))
    # (primary is cooling down, secondary disabled -> NVIDIA is tried, 401, then OpenRouter)
    assert (await h.chat(h.keys["app"], HI)).status_code == 200
    r = await admin.get("/admin/api/health/deployments")
    assert r.status_code == 200, r.text
    body = r.json()
    items = body["items"]
    primary = _by(items, "Gemini-Primary")
    assert primary["state"] == "cooling_down" and primary["reason"] == "deployment_cooldown"
    assert primary["cooldown_until"] is not None and primary["last_error_class"] == "rate_limited"
    assert primary["provider_ratelimit"]["source"] == "provider_reported"
    assert primary["provider_ratelimit"]["remaining_requests"] == 0
    assert _by(items, "Gemini-Secondary")["state"] == "disabled"
    assert _by(items, "Gemini-Secondary")["reason"] == "credential_disabled"
    nv = _by(items, "NVIDIA")
    assert nv["state"] == "quarantined" and nv["reason"] == "credential_quarantined"
    assert _by(items, "NVIDIA", "mock-tools")["state"] == "quarantined"
    orr = _by(items, "OpenRouter")
    assert orr["state"] == "healthy" and orr["last_success_at"] is not None
    assert {"providers", "pools"} <= set(body)
    text = json.dumps(body)
    for secret in FAKE_SECRETS.values():
        assert secret not in text
    assert "Incorrect API key provided" not in text  # no raw upstream error bodies


async def test_health_endpoint_circuit_half_open_and_filters(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    for _ in range(3):
        h.queue("gemini", "mock-text", {"behavior": "mock-500"})
        await h.chat(h.keys["app"], HI)
    items = (await admin.get("/admin/api/health/deployments?provider=gemini")).json()["items"]
    assert {i["provider_slug"] for i in items} == {"gemini"}
    primary = _by(items, "Gemini-Primary")
    assert (
        primary["state"] == "circuit_open"
        and primary["consecutive_failures"] == 3
        and primary["trip_count"] == 1
    )
    h.clock.advance(timedelta(seconds=31))
    primary = _by((await admin.get("/admin/api/health/deployments")).json()["items"], "Gemini-Primary")
    assert primary["state"] == "half_open" and primary["reason"] == "awaiting_probe"
    cid = await h.credential_id("groq", "Groq")
    only = (await admin.get(f"/admin/api/health/deployments?credential={cid}")).json()["items"]
    assert {i["credential_name"] for i in only} == {"Groq"} and len(only) == 3


async def test_health_endpoint_pool_cooldown(h: Harness) -> None:
    from tests.integration.test_quota_admission import pooled_doc

    await h.apply(pooled_doc([]))
    token, _ = await h.create_key("app")
    admin = await h.admin()
    h.queue("gemini", "mock-text", {"behavior": "mock-quota"})
    r = await h.chat(token, {"model": "gemini/mock-text", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 429  # quota on the pooled primary cools the whole pool: secondary skipped
    body = (await admin.get("/admin/api/health/deployments")).json()
    pool = next(p for p in body["pools"] if p["name"] == "gemini-project")
    assert pool["cooling_down"] is True and pool["cooldown_until"] is not None
    assert {i["state"] for i in body["items"]} == {"cooling_down"}
    assert {i["reason"] for i in body["items"]} == {"pool_cooldown"}


async def test_health_endpoint_requires_owner(ladder: Harness) -> None:
    h = ladder
    r = await h.client.get("/admin/api/health/deployments")
    assert r.status_code == 401
    r = await h.client.get(
        "/admin/api/health/deployments", headers={"authorization": f"Bearer {h.keys['app']}"}
    )
    assert r.status_code == 401
