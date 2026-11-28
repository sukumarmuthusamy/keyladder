"""Fallback policy, capability filtering and paid/free rules, observed at the mock upstreams and in traces."""

from __future__ import annotations

from typing import Any

from tests.integration.harness import CAPS_ALL, CAPS_TEXT, Harness, model_doc

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]


def _total_upstream(h: Harness) -> int:
    return sum(len(h.upstream_requests(p)) for p in ("gemini", "nvidia", "openrouter", "groq", "openai"))


async def test_rate_limit_falls_back_to_next_candidate(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-429"}, {"behavior": "mock-429"})
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200
    assert r.headers["x-keyladder-credential"] == "NVIDIA"
    assert r.headers["x-keyladder-attempts"] == "3"


async def test_invalid_request_is_not_retried_elsewhere(ladder: Harness) -> None:
    h = ladder
    h.queue(
        "gemini",
        "mock-text",
        {
            "status": 400,
            "json": {"error": {"message": "temperature is invalid", "type": "invalid_request_error"}},
        },
    )
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["code"] == "invalid_request" and "temperature is invalid" in err["message"]
    assert err["request_id"] == r.headers["x-request-id"]
    assert _total_upstream(h) == 1  # exactly one upstream request, no fallback
    rows = await h.ledger()
    assert len(rows) == 1 and rows[0].state == "settled"


async def test_context_too_long_is_not_retried(ladder: Harness) -> None:
    h = ladder
    h.queue("gemini", "mock-text", {"behavior": "mock-context"})
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 400 and r.json()["error"]["code"] == "context_too_long"
    assert _total_upstream(h) == 1


async def test_tools_request_never_sent_to_non_tool_model(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], {**HI, "tools": TOOLS})
    assert r.status_code == 200, r.text
    assert r.headers["x-keyladder-credential"] == "NVIDIA"
    assert r.headers["x-keyladder-model"] == "mock-tools"
    assert r.json()["choices"][0]["finish_reason"] == "tool_calls"
    assert h.upstream_requests("gemini") == [] and h.upstream_requests("openrouter") == []
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {(x["credential"], x["model"]): x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert "missing_capability:tools" in rejected[("Gemini-Primary", "mock-text")]
    assert trace.requirements is not None and "tools" in trace.requirements["required_capabilities"]


async def test_json_schema_request_only_reaches_json_schema_models(ladder: Harness) -> None:
    h = ladder
    rf = {
        "type": "json_schema",
        "json_schema": {
            "name": "answer",
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        },
    }
    r = await h.chat(h.keys["app"], {**HI, "response_format": rf})
    assert r.status_code == 200, r.text
    assert r.headers["x-keyladder-model"] == "mock-json"
    assert r.headers["x-keyladder-credential"] == "Groq"
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {(x["credential"], x["model"]): x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert "missing_capability:json_schema" in rejected[("Gemini-Primary", "mock-text")]
    assert _total_upstream(h) == 1


async def _add_paid(h: Harness, *, pricing: tuple[int, int] | None, paid_allowed: bool = True) -> None:
    await h.apply(
        {
            "models": [model_doc("openai", "mock-text", CAPS_ALL, free=False, pricing=pricing)],
            "credentials": [
                {
                    "provider": "openai",
                    "name": "OpenAI-paid",
                    "secret": "${SECRET_OPENAI}",
                    "priority": 0,  # above the whole free ladder
                    "paid_allowed": paid_allowed,
                    "models": [{"model": "mock-text", "rank": 0}],
                }
            ],
        }
    )


async def test_paid_model_never_used_by_default(ladder: Harness) -> None:
    h = ladder
    await _add_paid(h, pricing=(150_000, 600_000))
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200 and r.headers["x-keyladder-credential"] == "Gemini-Primary"
    assert h.upstream_requests("openai") == []
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {x["credential"]: x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert "paid_disabled" in rejected["OpenAI-paid"]


async def test_paid_never_a_fallback_for_a_free_request(ladder: Harness) -> None:
    h = ladder
    await _add_paid(h, pricing=(150_000, 600_000))
    await h.set_settings(paid_usage_enabled=True)
    for p in ("gemini", "nvidia", "openrouter", "groq"):
        h.queue(p, "mock-text", {"behavior": "mock-429"}, {"behavior": "mock-429"})
    await h.apply({"routes": [{"name": "everything", "config": {"version": 1, "max_attempts": 10}}]})
    r = await h.chat(h.keys["app"], {**HI, "model": "everything"})
    assert h.upstream_requests("openai") == []
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {x["credential"]: x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert "paid_fallback_not_allowed" in rejected["OpenAI-paid"]


async def test_paid_model_used_when_enabled_and_requested_with_max_tokens_bound(ladder: Harness) -> None:
    h = ladder
    await _add_paid(h, pricing=(150_000, 600_000))
    await h.set_settings(paid_usage_enabled=True)
    r = await h.chat(h.keys["app"], {**HI, "model": "openai/mock-text"})
    assert r.status_code == 200, r.text
    sent = h.upstream_requests("openai")[0]["body"]
    # the reservation's output bound is sent upstream so the cost ceiling holds
    assert sent.get("max_completion_tokens") == 4096 or sent.get("max_tokens") == 4096
    row = (await h.ledger())[0]
    assert row.reserved_cost_micro > 0 and row.settled_cost_micro > 0


async def test_unknown_price_paid_model_is_denied(ladder: Harness) -> None:
    h = ladder
    await _add_paid(h, pricing=None)
    await h.set_settings(paid_usage_enabled=True)
    r = await h.chat(h.keys["app"], {**HI, "model": "openai/mock-text"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_eligible_candidates"
    assert "price_unknown" in r.json()["error"]["message"]
    assert h.upstream_requests("openai") == []
    assert await h.ledger() == []


async def test_concrete_model_pin_never_falls_back_to_another_model(ladder: Harness) -> None:
    h = ladder
    await h.apply({"models": [model_doc("groq", "mock-text", CAPS_TEXT)]})
    h.queue("groq", "mock-tools", {"behavior": "mock-500"})
    r = await h.chat(h.keys["app"], {**HI, "model": "groq/mock-tools"})
    assert r.status_code == 502
    assert h.upstream_requests("nvidia") == [] and len(h.upstream_requests("groq")) == 1


async def test_auth_failure_quarantines_and_skips_same_credential(ladder: Harness) -> None:
    h = ladder
    h.queue("nvidia", "mock-text", {"behavior": "mock-401"})
    await h.set_credential("gemini", "Gemini-Primary", enabled=False)
    await h.set_credential("gemini", "Gemini-Secondary", enabled=False)
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200
    # NVIDIA's second deployment (mock-tools) is skipped: same dead key
    assert r.headers["x-keyladder-credential"] == "OpenRouter"
    assert len(h.upstream_requests("nvidia")) == 1
    async with h.maker() as db:
        from keyladder.db.models import Credential

        cred = await db.get(Credential, await h.credential_id("nvidia", "NVIDIA"))
        assert cred is not None and cred.health_state == "quarantined"
    r = await h.chat(h.keys["app"], HI)
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {(x["credential"], x["model"]): x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert "credential_quarantined" in rejected[("NVIDIA", "mock-text")]
