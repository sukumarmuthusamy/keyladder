"""Fresh-eyes review data-plane fixes: endpoint-scoped keys (m6), the key cost ceiling (m7), the
"known but not served" model error (m15) and ``error.retryable`` in error bodies (m2)."""

from __future__ import annotations

from typing import Any

from tests.integration.harness import AsyncAdmin, Harness, model_doc

HI = {"model": "auto", "messages": [{"role": "user", "content": "x"}]}


async def _project_id(admin: AsyncAdmin) -> str:
    items = (await admin.get("/admin/api/projects")).json()["items"]
    return str(next(p["id"] for p in items if p["slug"] == "app"))


async def _key(admin: AsyncAdmin, **fields: Any) -> tuple[str, str]:
    r = await admin.post(
        "/admin/api/keys", json={"name": "scoped", "project_id": await _project_id(admin), **fields}
    )
    assert r.status_code == 201, r.text
    return r.json()["token"], r.json()["key"]["id"]


# ---------------------------------------------------------------- m6


async def test_endpoint_scoped_key_is_refused_elsewhere_with_a_clear_403(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    token, kid = await _key(admin, allowed_endpoints=["embeddings", "embeddings"])
    key = (await admin.get(f"/admin/api/keys/{kid}")).json()
    assert key["allowed_endpoints"] == ["embeddings"]

    r = await h.chat(token, HI)
    assert r.status_code == 403, r.text
    err = r.json()["error"]
    assert err["code"] == "endpoint_not_allowed" and err["retryable"] is False
    assert "/v1/chat/completions" in err["message"] and "embeddings" in err["message"]
    r = await h.client.get("/v1/models", headers={"authorization": f"Bearer {token}"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "endpoint_not_allowed"
    body = {"model": "auto", "max_tokens": 16, "messages": [{"role": "user", "content": "x"}]}
    r = await h.client.post("/v1/messages", json=body, headers={"x-api-key": token})
    assert r.status_code == 403
    assert r.json()["type"] == "error" and r.json()["error"]["type"] == "permission_error"
    assert r.json()["error"]["retryable"] is False
    assert not h.upstream_requests("gemini")  # nothing was dispatched

    upd = await admin.patch(f"/admin/api/keys/{kid}", json={"allowed_endpoints": ["models", "chat"]})
    assert upd.status_code == 200 and upd.json()["allowed_endpoints"] == ["chat", "models"]
    assert (await h.chat(token, HI)).status_code == 200
    assert (await h.client.get("/v1/models", headers={"authorization": f"Bearer {token}"})).status_code == 200
    # null lifts the restriction; unknown endpoint names are rejected
    assert (await admin.patch(f"/admin/api/keys/{kid}", json={"allowed_endpoints": None})).json()[
        "allowed_endpoints"
    ] is None
    bad = await admin.patch(f"/admin/api/keys/{kid}", json={"allowed_endpoints": ["files"]})
    assert bad.status_code == 400


# ---------------------------------------------------------------- m7


async def test_key_cost_ceiling_refuses_paid_candidates_above_it(h: Harness) -> None:
    # $1/MTok in, $2/MTok out, billing-enabled credential, paid usage on
    await h.apply(
        {
            "projects": [{"slug": "app", "name": "App"}],
            "models": [
                model_doc(
                    "openai", "mock-text", {"chat": "documented"}, free=False, pricing=(10**6, 2 * 10**6)
                )
            ],
            "credentials": [
                {
                    "provider": "openai",
                    "name": "OpenAI",
                    "secret": "${SECRET_OPENAI}",
                    "paid_allowed": True,
                    "models": [{"model": "mock-text"}],
                }
            ],
        }
    )
    await h.set_credential("openai", "OpenAI", billing="paid")
    await h.set_settings(paid_usage_enabled=True)
    admin = await h.admin()
    token, kid = await _key(admin, max_cost_micro_usd=100)
    body = {**HI, "model": "openai/mock-text", "max_tokens": 100}  # about 200 micro-USD at most
    r = await h.chat(token, body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "no_eligible_candidates"
    assert "cost_ceiling_exceeded" in r.json()["error"]["message"]
    # the simulator, as this key, shows the same reason
    sim = (await admin.post("/admin/api/simulate", json={"key_id": kid, "model": "openai/mock-text"})).json()
    assert "cost_ceiling_exceeded" in sim["plan"]["rejected"][0]["reasons"]
    upd = await admin.patch(f"/admin/api/keys/{kid}", json={"max_cost_micro_usd": 100_000})
    assert upd.status_code == 200 and upd.json()["max_cost_micro_usd"] == 100_000
    assert (await h.chat(token, body)).status_code == 200
    assert (await admin.patch(f"/admin/api/keys/{kid}", json={"max_cost_micro_usd": -1})).status_code == 400


# ---------------------------------------------------------------- m15


async def test_catalog_model_without_a_credential_says_so(h: Harness) -> None:
    await h.apply(
        {
            "projects": [{"slug": "app", "name": "App"}],
            "credentials": [{"provider": "gemini", "name": "Gemini", "secret": "${SECRET_GEMINI_PRIMARY}"}],
        }
    )
    token, _ = await h.create_key("app")
    r = await h.chat(token, {**HI, "model": "groq/openai/gpt-oss-120b"})
    assert r.status_code == 404, r.text
    err = r.json()["error"]
    assert err["code"] == "model_not_served" and err["param"] == "model"
    assert err["message"] == (
        "model 'groq/openai/gpt-oss-120b' is known but no enabled credential can serve it "
        "(add a groq credential)"
    )
    r = await h.chat(token, {**HI, "model": "no-such-model-anywhere"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"


# ---------------------------------------------------------------- m2


async def test_error_bodies_say_whether_a_retry_can_help(ladder: Harness) -> None:
    h = ladder
    r = await h.chat("kl-not-a-real-key", HI)
    assert r.status_code == 401 and r.json()["error"]["retryable"] is False
    await h.set_settings(kill_switch=True)
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 503 and r.json()["error"]["code"] == "kill_switch_active"
    # an operator action: not retryable, and no invented Retry-After (docs/api.md)
    assert r.json()["error"]["retryable"] is False and "retry-after" not in r.headers
    await h.set_settings(kill_switch=False)
    await h.apply(
        {
            "limits": [
                {
                    "name": "one-a-day",
                    "scope_type": "project",
                    "scope": "app",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 1,
                }
            ]
        }
    )
    assert (await h.chat(h.keys["app"], HI)).status_code == 200
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 429 and r.json()["error"]["code"] == "quota_exhausted"
    assert r.json()["error"]["retryable"] is True and "retry-after" in r.headers
