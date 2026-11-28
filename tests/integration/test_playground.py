"""POST /admin/api/playground: the dashboard playground runs the real /v1 pipeline as a project."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select

from keyladder.db.models import AuditEvent, Project
from keyladder.db.tx import write_tx
from tests.integration.harness import Harness
from tests.integration.test_fallback_policy import _add_paid

SECRET_PROMPT = "my private prompt text 4711"


async def _pid(h: Harness, slug: str = "app") -> str:
    async with h.maker() as db:
        return (await db.execute(select(Project.id).where(Project.slug == slug))).scalar_one()


def _body(pid: str, **kw: Any) -> dict[str, Any]:
    return {
        "project_id": pid,
        "model": "auto",
        "messages": [{"role": "user", "content": SECRET_PROMPT}],
        **kw,
    }


async def test_playground_runs_the_pipeline_and_tags_the_trace(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    pid = await _pid(h)
    r = await admin.post("/admin/api/playground", json=_body(pid, max_tokens=50, temperature=0.2))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["response"]["object"] == "chat.completion"
    assert out["response"]["choices"][0]["message"]["content"] == f"Mock reply to: {SECRET_PROMPT}"
    assert out["served_by"]["credential"] == "Gemini-Primary" and out["served_by"]["attempts"] == 1
    trace = await h.trace(out["trace_id"])
    assert trace.endpoint == "/admin/api/playground" and trace.decision["source"] == "playground"
    assert trace.project_id == pid and trace.key_id is None and trace.status == "success"
    rows = await h.ledger()
    assert len(rows) == 1 and rows[0].project_id == pid and rows[0].key_id is None
    async with h.maker() as db:
        audit = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "playground.request")))
            .scalars()
            .all()
        )
    assert len(audit) == 1 and audit[0].resource_id == pid
    assert audit[0].details["trace_id"] == out["trace_id"]
    assert SECRET_PROMPT not in json.dumps(audit[0].details)  # metadata only
    assert SECRET_PROMPT not in json.dumps(trace.decision)


async def test_playground_counts_against_project_limits(ladder: Harness) -> None:
    h = ladder
    await h.apply(
        {
            "limits": [
                {
                    "name": "app-one",
                    "scope_type": "project",
                    "scope": "app",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 1,
                }
            ]
        }
    )
    admin = await h.admin()
    pid = await _pid(h)
    assert (await admin.post("/admin/api/playground", json=_body(pid))).status_code == 200
    r = await admin.post("/admin/api/playground", json=_body(pid))
    assert r.status_code == 429 and r.json()["error"]["code"] == "quota_exhausted"
    # and the virtual-key traffic of that project sees the same usage
    assert (
        await h.chat(h.keys["app"], {"model": "auto", "messages": [{"role": "user", "content": "x"}]})
    ).status_code == 429


async def test_playground_never_enables_paid_usage(ladder: Harness) -> None:
    h = ladder
    await _add_paid(h, pricing=(150_000, 600_000))
    admin = await h.admin()
    pid = await _pid(h)
    r = await admin.post("/admin/api/playground", json=_body(pid, model="openai/mock-text"))
    assert r.status_code == 400 and "paid_disabled" in r.json()["error"]["message"]
    assert h.upstream_requests("openai") == []
    r = await admin.post("/admin/api/playground", json=_body(pid, overrides={"free_only": False}))
    assert r.status_code == 200 and r.json()["served_by"]["credential"] == "Gemini-Primary"


async def test_playground_respects_project_route_permissions_and_state(ladder: Harness) -> None:
    h = ladder
    await h.apply({"projects": [{"slug": "narrow", "name": "Narrow", "allowed_routes": ["free"]}]})
    admin = await h.admin()
    narrow = await _pid(h, "narrow")
    r = await admin.post("/admin/api/playground", json=_body(narrow, model="auto"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "route_not_allowed_for_key"
    r = await admin.post("/admin/api/playground", json=_body(narrow, model="gemini/mock-text"))
    assert r.status_code == 400  # a route-restricted project cannot pin concrete models
    async with h.maker() as db, write_tx(db):
        row = await db.get(Project, narrow)
        assert row is not None
        row.enabled = False
    r = await admin.post("/admin/api/playground", json=_body(narrow, model="free"))
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    r = await admin.post("/admin/api/playground", json=_body("01HZZZZZZZZZZZZZZZZZZZZZZZ"))
    assert r.status_code == 404


async def test_playground_requires_csrf_and_origin(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    pid = await _pid(h)
    no_csrf = await h.client.post(
        "/admin/api/playground", json=_body(pid), headers={"origin": "http://localhost"}
    )
    assert no_csrf.status_code in (401, 403)
    evil = await h.client.post(
        "/admin/api/playground",
        json=_body(pid),
        headers={"origin": "http://evil.example", "x-csrf-token": admin.csrf},
    )
    assert evil.status_code == 403
    key = await h.client.post(
        "/admin/api/playground", json=_body(pid), headers={"authorization": f"Bearer {h.keys['app']}"}
    )
    assert key.status_code == 401
    assert await h.ledger() == [] and h.upstream_requests("gemini") == []


async def test_playground_streaming_and_overrides(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    pid = await _pid(h)
    h.queue("gemini", "mock-text", {"behavior": "mock-429"})
    r = await admin.post("/admin/api/playground", json=_body(pid, stream=True, overrides={"max_attempts": 1}))
    assert r.status_code == 429  # max_attempts=1 narrowed: no fallback to the secondary
    r = await admin.post("/admin/api/playground", json=_body(pid, stream=True))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["x-keyladder-trace-id"] == r.headers["x-request-id"]
    assert r.text.rstrip().endswith("data: [DONE]")
    trace = await h.trace(r.headers["x-keyladder-trace-id"])
    assert trace.stream and trace.decision["source"] == "playground"


async def test_playground_tools(ladder: Harness) -> None:
    from tests.integration.test_fallback_policy import TOOLS

    h = ladder
    admin = await h.admin()
    pid = await _pid(h)
    r = await admin.post("/admin/api/playground", json=_body(pid, tools=TOOLS, tool_choice="auto"))
    assert r.status_code == 200, r.text
    assert r.json()["response"]["choices"][0]["finish_reason"] == "tool_calls"
    assert r.json()["served_by"]["model"] == "mock-tools"
