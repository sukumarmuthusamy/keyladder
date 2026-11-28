"""Data-plane security: key lifecycle, project isolation, surface separation, secret hygiene."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text

from keyladder.db.models import VirtualKey
from keyladder.db.tx import write_tx
from tests.integration.harness import CAPS_TEXT, FAKE_SECRETS, Harness, model_doc

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


async def test_revoked_key_is_denied_immediately(ladder: Harness) -> None:
    h = ladder
    token, key_id = await h.create_key("app", name="revoke-me")
    assert (await h.chat(token, HI)).status_code == 200
    async with h.maker() as db, write_tx(db):
        row = await db.get(VirtualKey, key_id)
        assert row is not None
        row.revoked_at = h.clock.now()
    r = await h.chat(token, HI)
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


async def test_expired_key_is_denied(ladder: Harness) -> None:
    h = ladder
    token, _ = await h.create_key("app", expires_at=h.clock.now() + timedelta(minutes=5))
    assert (await h.chat(token, HI)).status_code == 200
    h.clock.advance(timedelta(minutes=6))
    assert (await h.chat(token, HI)).status_code == 401


async def test_unknown_malformed_and_missing_keys_get_one_generic_401(ladder: Harness) -> None:
    h = ladder
    bodies = set()
    for headers in (
        {},
        {"authorization": "Bearer kl-0000000000-" + "A" * 43},
        {"authorization": "Bearer nonsense"},
        {"authorization": "Basic Zm9vOmJhcg=="},
    ):
        r = await h.client.post("/v1/chat/completions", json=HI, headers=headers)
        assert r.status_code == 401
        bodies.add(r.json()["error"]["message"])
    assert len(bodies) == 1


async def test_project_isolation(ladder: Harness) -> None:
    h = ladder
    await h.apply(
        {
            "projects": [
                {"slug": "a", "name": "A", "allowed_routes": ["a-route"]},
                {"slug": "b", "name": "B"},
            ],
            "routes": [
                {"name": "a-route", "config": {"version": 1}},
                {"name": "b-route", "config": {"version": 1, "targets": [{"provider": "groq"}]}},
            ],
            "models": [model_doc("openrouter", "mock-text", CAPS_TEXT)],
            "credentials": [
                {
                    "provider": "openrouter",
                    "name": "OpenRouter",
                    "secret": "${SECRET_OPENROUTER}",
                    "allowed_projects": ["b"],
                }
            ],
        }
    )
    key_a, _ = await h.create_key("a")
    r = await h.chat(key_a, {**HI, "model": "b-route"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "route_not_allowed_for_key"
    r = await h.chat(key_a, {**HI, "model": "a-route"})
    assert r.status_code == 200
    trace = await h.trace(r.headers["x-request-id"])
    rejected = {x["credential"]: x["reasons"] for x in trace.decision["plan"]["rejected"]}
    assert "credential_project_denied" in rejected["OpenRouter"]


async def test_session_cookie_is_not_accepted_on_v1_and_keys_not_on_admin(ladder: Harness) -> None:
    h = ladder
    r = await h.client.post(
        "/v1/chat/completions",
        json=HI,
        headers={"cookie": "keyladder_session_8787=whatever; keyladder_session=x"},
    )
    assert r.status_code == 401
    r = await h.client.get("/admin/api/credentials", headers={"authorization": f"Bearer {h.keys['app']}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "api_key_not_allowed"
    r = await h.client.get("/v1/models", headers={"x-api-key": h.keys["app"]})
    assert r.status_code == 200  # keys work on the data plane only


async def test_kill_switch_refuses_traffic(ladder: Harness) -> None:
    h = ladder
    await h.set_settings(kill_switch=True)
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 503 and r.json()["error"]["code"] == "kill_switch_active"
    assert sum(len(h.upstream_requests(p)) for p in ("gemini", "nvidia")) == 0


async def _dump_db(h: Harness) -> str:
    tables = [
        "usage_entries",
        "requests",
        "request_attempts",
        "deployment_health",
        "audit_events",
        "credentials",
        "app_settings",
    ]
    out = []
    async with h.maker() as db:
        for t in tables:
            rows = (await db.execute(text(f"SELECT * FROM {t}"))).all()  # noqa: S608 - fixed names
            out.append(
                json.dumps(
                    [list(r) for r in rows], default=lambda v: v.hex() if isinstance(v, bytes) else str(v)
                )
            )
    return "\n".join(out)


async def test_secrets_never_leak_to_responses_traces_ledger_or_logs(
    ladder: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    h = ladder
    caplog.set_level(logging.DEBUG)
    leaked_primary = FAKE_SECRETS["SECRET_GEMINI_PRIMARY"]
    # A malicious upstream echoes the credential's own key and another key-like string in its error.
    evil = f"invalid key {leaked_primary} (also tried sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX0123456789)"
    h.queue(
        "gemini", "mock-text", {"status": 500, "json": {"error": {"message": evil, "type": "server_error"}}}
    )
    h.queue(
        "nvidia",
        "mock-text",
        {
            "status": 400,
            "json": {"error": {"message": f"bad request for key {FAKE_SECRETS['SECRET_NVIDIA']}"}},
        },
    )
    await h.set_credential("gemini", "Gemini-Secondary", enabled=False)
    texts: list[str] = []
    r = await h.chat(h.keys["app"], HI)  # primary 500 (scrubbed) -> NVIDIA 400 (scrubbed, no fallback)
    texts.append(r.text + json.dumps(dict(r.headers)))
    assert r.status_code == 400
    assert "[REDACTED]" in r.text
    r = await h.chat(h.keys["app"], {**HI, "stream": True})
    texts.append(r.text + json.dumps(dict(r.headers)))
    r = await h.client.get("/v1/models", headers={"authorization": f"Bearer {h.keys['app']}"})
    texts.append(r.text)
    await h.drain()
    texts.append(await _dump_db(h))
    texts.append("\n".join(f"{rec.getMessage()} {rec.__dict__}" for rec in caplog.records))
    texts.append(caplog.text)
    blob = "\n".join(texts)
    for name, secret in FAKE_SECRETS.items():
        assert secret not in blob, f"{name} leaked"
    assert "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX0123456789" not in blob
    assert h.keys["app"] not in blob.replace(f"Bearer {h.keys['app']}", "")
    # ...but the upstream really did receive the secret (the adapter authenticated)
    assert h.upstream_requests("gemini")
    traces = await h.traces()
    first = traces[0]
    attempt_msgs: list[Any] = [a.get("message") for a in first.decision["attempts"]]
    assert any(m and "[REDACTED]" in m for m in attempt_msgs)
