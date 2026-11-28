"""``/admin/api/evals``: owner session + CSRF, background runs, reports, comparison, limits, isolation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from keyladder.api.admin import evals as evals_api
from keyladder.db.models import AuditEvent, Credential, EvalRun, RequestTrace, UsageEntry, VirtualKey
from tests.evals.conftest import scenario, write
from tests.integration.harness import AsyncAdmin, Harness, harness


@pytest.fixture
async def h(data_dir: Path, setup_capture: Any, tmp_path: Path) -> AsyncIterator[Harness]:
    suite = tmp_path / "suite"
    write(suite / "ok.yaml", scenario())
    broken = scenario(id="test.broken", category="policy")
    broken["requests"][0]["expect"]["served_by"] = "G1/mock-text"
    write(suite / "broken.yaml", broken)
    write(suite / "slow.yaml", scenario(id="test.slow", slow=True))
    async with harness(data_dir) as hh:
        hh.app.state.eval_suite_dir = suite
        yield hh


async def _wait(admin: AsyncAdmin, run_id: str) -> dict[str, Any]:
    for _ in range(600):
        r = await admin.get(f"/admin/api/evals/runs/{run_id}")
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        if body["status"] not in ("queued", "running"):
            return body
        await asyncio.sleep(0.05)
    raise AssertionError("run did not finish")


async def _counts(h: Harness) -> dict[str, int]:
    async with h.maker() as db:
        return {
            m.__name__: (await db.execute(select(func.count()).select_from(m))).scalar_one()
            for m in (RequestTrace, UsageEntry, Credential, VirtualKey, EvalRun)
        }


async def test_requires_owner_session_and_csrf(h: Harness) -> None:
    r = await h.client.get("/admin/api/evals/scenarios")
    assert r.status_code == 401
    r = await h.client.post("/admin/api/evals/runs", json={}, headers={"origin": "http://localhost"})
    assert r.status_code == 401
    admin = await h.admin()
    # signed in, but no request token
    r = await h.client.get("/admin/api/evals/runs", headers={"origin": "http://localhost"})
    assert r.status_code == 401
    r = await h.client.post("/admin/api/evals/runs", json={}, headers={"origin": "http://localhost"})
    assert r.status_code in (401, 403)
    # cross-origin mutation with a valid token is refused
    r = await h.client.post(
        "/admin/api/evals/runs",
        json={},
        headers={"origin": "http://evil.example", "x-csrf-token": admin.csrf},
    )
    assert r.status_code in (401, 403)
    # virtual keys are never accepted on the admin API
    token, _ = await _key(h)
    r = await h.client.get("/admin/api/evals/scenarios", headers={"authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert (await admin.get("/admin/api/evals/scenarios")).status_code == 200


async def _key(h: Harness) -> tuple[str, str]:
    await h.apply({"projects": [{"slug": "p", "name": "P"}]})
    return await h.create_key("p")


async def test_list_scenarios(h: Harness) -> None:
    admin = await h.admin()
    r = await admin.get("/admin/api/evals/scenarios")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True
    ids = {s["id"]: s for s in body["items"]}
    assert set(ids) == {"test.ladder", "test.broken", "test.slow"}
    assert ids["test.slow"]["slow"] is True and ids["test.ladder"]["requests"] == 1


async def test_run_lifecycle_report_compare_and_isolation(h: Harness) -> None:
    admin = await h.admin()
    before = await _counts(h)
    r = await admin.post("/admin/api/evals/runs", json={"scenario_ids": ["test.ladder"], "label": "baseline"})
    assert r.status_code == 202, r.text
    run_a = r.json()
    assert run_a["status"] in ("queued", "running") and run_a["progress"]["total"] == 1
    busy = await admin.post("/admin/api/evals/runs", json={})
    assert busy.status_code == 409  # at most one run at a time
    done = await _wait(admin, run_a["id"])
    assert done["status"] == "passed" and done["verdict"] == "pass"
    assert done["config_hash"] and done["progress"]["done"] == 1
    sc = done["report"]["scenarios"][0]
    assert sc["id"] == "test.ladder" and all(c["passed"] for c in sc["checks"])
    assert {g["key"] for g in done["gates"]} >= {"fallback_success", "secret_leaks"}

    r = await admin.post("/admin/api/evals/runs", json={"scenario_ids": ["test"], "label": "all"})
    run_b = await _wait(admin, r.json()["id"])
    assert run_b["status"] == "failed" and run_b["scenarios"]["skipped"] == 1
    failed = next(s for s in run_b["report"]["scenarios"] if s["id"] == "test.broken")
    assert [c["id"] for c in failed["checks"] if not c["passed"]] == ["r1.served_by"]

    for fmt, ctype in (("json", "application/json"), ("md", "text/markdown"), ("html", "text/html")):
        rep = await admin.get(f"/admin/api/evals/runs/{run_a['id']}/report?format={fmt}")
        assert rep.status_code == 200 and rep.headers["content-type"].startswith(ctype)
        assert "attachment" in rep.headers["content-disposition"]
        assert "default-src 'none'" in rep.headers["content-security-policy"]
        assert "FAKE-EVAL-SECRET" not in rep.text

    listed = await admin.get("/admin/api/evals/runs")
    assert listed.status_code == 200 and listed.json()["total"] == 2
    assert listed.json()["items"][0]["id"] == run_b["id"]  # newest first

    cmp = await admin.get(f"/admin/api/evals/compare?a={run_a['id']}&b={run_b['id']}")
    assert cmp.status_code == 200
    body = cmp.json()
    assert body["a"]["label"] == "baseline" and body["b"]["label"] == "all"
    assert any(s["id"] == "test.broken" for s in body["scenarios"])

    # isolation: the runs touched nothing but eval_runs (and the audit log) in this gateway's database
    after = await _counts(h)
    assert after["EvalRun"] == before["EvalRun"] + 2
    for table in ("RequestTrace", "UsageEntry", "Credential", "VirtualKey"):
        assert after[table] == before[table], table
    assert h.upstream_requests("gemini") == [] and h.upstream_requests("groq") == []

    d = await admin.delete(f"/admin/api/evals/runs/{run_a['id']}")
    assert d.status_code == 200
    assert (await admin.get(f"/admin/api/evals/runs/{run_a['id']}")).status_code == 404
    async with h.maker() as db:
        actions = set((await db.execute(select(AuditEvent.action))).scalars())
    assert {"eval.run.start", "eval.run.delete"} <= actions


async def test_limits_and_validation(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = await h.admin()
    r = await admin.post("/admin/api/evals/runs", json={"scenario_ids": ["no.such"]})
    assert r.status_code == 400
    r = await admin.post("/admin/api/evals/runs", json={"surprise": 1})
    assert r.status_code in (400, 422)
    monkeypatch.setattr(evals_api, "MAX_CLIENT_REQUESTS_PER_RUN", 1)
    r = await admin.post(
        "/admin/api/evals/runs", json={"scenario_ids": ["test.ladder"], "check_reproducibility": True}
    )
    assert r.status_code == 400 and "simulated client requests" in r.text
    r = await admin.get("/admin/api/evals/runs/nope/report")
    assert r.status_code == 404


async def test_policy_comparison_run(h: Harness) -> None:
    admin = await h.admin()
    r = await admin.post(
        "/admin/api/evals/runs",
        json={
            "scenario_ids": ["test.ladder"],
            "compare_policy": {"name": "one-shot", "route_overrides": {"max_attempts": 1}},
        },
    )
    assert r.status_code == 202, r.text
    done = await _wait(admin, r.json()["id"])
    assert done["status"] == "passed" and done["progress"]["passes"] == 2
    assert done["report"]["comparison"]["b"]["label"] == "one-shot"


async def test_orphaned_runs_are_marked_interrupted(h: Harness) -> None:
    admin = await h.admin()
    from keyladder.db.tx import write_tx
    from keyladder.ids import new_ulid

    async with h.maker() as db, write_tx(db):
        db.add(
            EvalRun(
                id=new_ulid(), created_at=h.clock.now(), status="running", suite_version="pending", config={}
            )
        )
    r = await admin.get("/admin/api/evals/runs")
    item = r.json()["items"][0]
    assert item["status"] == "error" and "interrupted" in item["error"]
