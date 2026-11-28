"""N3 (review 3): an owner resolve racing the executor's late settlement must not lose the settlement."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select, update

from keyladder.api.admin import integration as integ
from keyladder.db.models import AuditEvent, UsageEntry
from keyladder.quota import admission
from tests.integration.conftest import ladder_doc
from tests.integration.harness import Harness


async def test_resolve_conflicts_when_settled_concurrently(
    hb: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = hb
    if h.keys["backend"] != "postgres":
        pytest.skip("SQLite serialises writers with BEGIN IMMEDIATE; the race needs concurrent writers")
    await h.apply(ladder_doc())
    token, _ = await h.create_key("app")
    r = await h.chat(token, {"model": "gemini/mock-text", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 200
    async with h.maker() as db:
        eid = (await db.execute(select(UsageEntry.id))).scalar_one()
        await db.execute(update(UsageEntry).values(state="uncertain"))
        await db.commit()
    real = integ.record_audit
    late: dict[str, Any] = {}

    async def hooked(*a: Any, **kw: Any) -> Any:
        # the executor's late settlement commits while the owner's resolve transaction is open
        late["ok"] = await admission.settle(
            h.maker,
            eid,
            input_tokens=77,
            output_tokens=5,
            cost_micro=0,
            confidence="observed",
            now=h.clock.now(),
        )
        return await real(*a, **kw)

    monkeypatch.setattr(integ, "record_audit", hooked)
    admin = await h.admin()
    r = await admin.post(f"/admin/api/ledger/{eid}/resolve", json={"action": "release"})
    assert late["ok"] is True
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    async with h.maker() as db:
        row = await db.get(UsageEntry, eid)
        assert row is not None and row.state == "settled" and row.settled_input_tokens == 77  # not lost
        audit = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "ledger.resolve")))
            .scalars()
            .all()
        )
        assert audit == []  # the refused resolve left no misleading audit row
