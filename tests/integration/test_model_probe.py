"""POST /admin/api/models/{id}/probe (review M5): capability probes from the dashboard, with the CLI's plan,
caps, paid refusal and recording; explicit consent; dry run; audited. Mock upstreams only."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import select

from keyladder.db.models import AuditEvent, ModelEntry
from keyladder.services.models import effective_model
from tests.integration.harness import FAKE_SECRETS, Harness
from tests.integration.test_fallback_policy import _add_paid

PROMPT_FRAGMENT = "Reply with the single word"


async def _no_sleep(_: float) -> None:
    return None


async def _setup(h: Harness) -> Any:
    h.app.state.probe_sleep = _no_sleep
    return await h.admin()


async def _probe(admin: Any, model_row_id: str, **body: Any) -> Any:
    return await admin.post(f"/admin/api/models/{model_row_id}/probe", json=body)


async def _audit(h: Harness, action: str) -> list[AuditEvent]:
    async with h.maker() as db:
        return list((await db.execute(select(AuditEvent).where(AuditEvent.action == action))).scalars())


async def test_dry_run_returns_the_plan_without_any_probe_call(ladder: Harness) -> None:
    h = ladder
    admin = await _setup(h)
    mid = await h.model_row_id("groq", "mock-json")
    r = await _probe(admin, mid, dry_run=True)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["dry_run"] is True and out["confirmed"] is False and out["calls_made"] == 0
    assert out["credential"] == "groq/Groq" and out["model"] == "mock-json"
    # documented-unsupported tools are skipped; vision only on request
    assert [p["probe"] for p in out["plan"]] == ["chat", "streaming", "json_object", "json_schema"]
    assert out["planned_calls"] == 4 and out["estimated_tokens"]["max_output"] > 0
    assert any(s["probe"] == "tools" and s["reason"] == "documented unsupported" for s in out["skipped"])
    assert out["outcomes"] == []
    assert h.upstream_requests("groq") == []  # no inference
    (event,) = await _audit(h, "model.probe")
    assert event.details["dry_run"] is True and event.details["executed"] is False
    assert event.details["planned_calls"] == 4 and event.details["calls_made"] == 0


async def test_running_needs_explicit_consent(ladder: Harness) -> None:
    h = ladder
    admin = await _setup(h)
    mid = await h.model_row_id("groq", "mock-json")
    r = await _probe(admin, mid)
    assert r.status_code == 400 and r.json()["error"]["param"] == "consent"
    r = await _probe(admin, mid, consent=False, dry_run=False)
    assert r.status_code == 400
    assert h.upstream_requests("groq") == []
    assert await _audit(h, "model.probe") == []


async def test_consented_run_probes_records_and_audits(ladder: Harness) -> None:
    h = ladder
    admin = await _setup(h)
    mid = await h.model_row_id("groq", "mock-json")
    r = await _probe(admin, mid, consent=True, include_vision=False)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["confirmed"] is True and out["calls_made"] == 4
    results = {o["probe"]: o for o in out["outcomes"]}
    assert set(results) == {"chat", "streaming", "json_object", "json_schema"}
    assert results["chat"]["result"] == "verified" and results["chat"]["written"] is True
    calls = h.upstream_requests("groq")
    assert len(calls) == 4
    # recorded on the model, as the CLI does
    async with h.maker() as db:
        row = (await db.execute(select(ModelEntry).where(ModelEntry.id == mid))).scalar_one()
        caps = effective_model(row)["capabilities"]
    assert caps["chat"]["state"] == "verified" and caps["chat"]["source"] == "live_probe"
    (event,) = await _audit(h, "model.probe")
    assert event.details["executed"] is True and event.details["calls_made"] == 4
    assert event.details["results"]["chat"] == "verified"
    # no prompt, response or secret in the API output or the audit trail
    blob = r.text + json.dumps(event.details)
    assert PROMPT_FRAGMENT not in blob
    assert all(secret not in blob for secret in FAKE_SECRETS.values())


async def test_paid_target_is_refused_like_the_cli(ladder: Harness) -> None:
    h = ladder
    await _add_paid(h, pricing=(150_000, 600_000))
    admin = await _setup(h)
    mid = await h.model_row_id("openai", "mock-text")
    r = await _probe(admin, mid, consent=True)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["plan"] == [] and out["calls_made"] == 0
    (skip,) = [s for s in out["skipped"] if s["model"] == "mock-text"]
    assert skip["reason"].startswith("refused:")
    assert h.upstream_requests("openai") == []
    # allow_paid alone is not enough: the gateway's paid switch is still off
    r = await _probe(admin, mid, consent=True, allow_paid=True)
    assert r.json()["plan"] == [] and h.upstream_requests("openai") == []
    # with the paid switch on as well, it is planned (and flagged)
    await h.set_settings(paid_usage_enabled=True)
    r = await _probe(admin, mid, dry_run=True, allow_paid=True)
    out = r.json()
    assert out["plan"] and all(p["paid"] for p in out["plan"]) and out["warnings"]


async def test_credential_choice_and_validation(ladder: Harness) -> None:
    h = ladder
    admin = await _setup(h)
    mid = await h.model_row_id("gemini", "mock-text")
    r = await _probe(admin, mid, dry_run=True)
    assert r.json()["credential"] == "gemini/Gemini-Primary"  # first by priority
    secondary = await h.credential_id("gemini", "Gemini-Secondary")
    r = await _probe(admin, mid, dry_run=True, credential_id=secondary)
    assert r.json()["credential"] == "gemini/Gemini-Secondary"
    other = await h.credential_id("groq", "Groq")
    r = await _probe(admin, mid, dry_run=True, credential_id=other)
    assert r.status_code == 400 and r.json()["error"]["param"] == "credential_id"
    assert (await _probe(admin, "nope", dry_run=True)).status_code == 404


async def test_one_probe_run_at_a_time(ladder: Harness) -> None:
    h = ladder
    admin = await _setup(h)
    mid = await h.model_row_id("groq", "mock-json")
    lock = asyncio.Lock()
    h.app.state.probe_lock = lock
    await lock.acquire()
    try:
        r = await _probe(admin, mid, dry_run=True)
        assert r.status_code == 409
    finally:
        lock.release()
    assert (await _probe(admin, mid, dry_run=True)).status_code == 200


async def test_probe_requires_the_owner(ladder: Harness) -> None:
    h = ladder
    mid = await h.model_row_id("groq", "mock-json")
    r = await h.client.post(
        f"/admin/api/models/{mid}/probe",
        json={"dry_run": True},
        headers={"authorization": f"Bearer {h.keys['app']}", "origin": "http://localhost"},
    )
    assert r.status_code == 401
