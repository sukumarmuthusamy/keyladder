"""N11 (review 3): a lost lease never silently drops usage or dispatches an untracked attempt."""

from __future__ import annotations

from typing import Any

import pytest

from keyladder.quota import admission
from tests.integration.harness import Harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


async def test_lost_lease_before_dispatch_is_not_dispatched(
    ladder: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = ladder
    real = admission.mark_dispatched
    calls = {"n": 0}

    async def reconciler_wins_first(maker: Any, entry_id: str, now: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:  # the reconciler released the expired, undispatched row just before
            await admission.release(maker, entry_id, now, note="lease expired before dispatch")
        return await real(maker, entry_id, now)

    monkeypatch.setattr(admission, "mark_dispatched", reconciler_wins_first)
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200, r.text
    assert r.headers["x-keyladder-credential"] == "Gemini-Secondary"
    assert len(h.upstream_requests("gemini")) == 1  # the untracked attempt was never sent
    rows = await h.ledger()
    assert [x.state for x in rows] == ["released", "settled"]
    attempts = (await h.trace(r.headers["x-request-id"])).decision["attempts"]
    assert attempts[0]["outcome"] == "lease_lost"


async def test_lost_lease_at_settlement_records_an_adjustment(
    ladder: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = ladder
    real = admission.settle

    async def reconciler_wins(maker: Any, entry_id: str, **kw: Any) -> bool:
        # the row was released by the reconciler while the (slow) upstream call was in flight
        from sqlalchemy import update

        from keyladder.db.models import UsageEntry

        stmt = update(UsageEntry).where(UsageEntry.id == entry_id).values(state="released")
        session = kw.get("session")
        if session is not None:  # settlement runs inside the caller's transaction
            await session.execute(stmt)
        else:
            async with maker() as db:
                await db.execute(stmt)
                await db.commit()
        return await real(maker, entry_id, **kw)

    monkeypatch.setattr(admission, "settle", reconciler_wins)
    r = await h.chat(h.keys["app"], HI)
    assert r.status_code == 200
    rows = await h.ledger()
    assert sorted((x.kind, x.state) for x in rows) == [("adjustment", "settled"), ("attempt", "released")]
    adj = next(x for x in rows if x.kind == "adjustment")
    assert adj.settled_input_tokens == r.json()["usage"]["prompt_tokens"]
    assert adj.note and "ledger_settle_lost" in adj.note
    assert "ledger_settle_lost" in r.headers.get("x-keyladder-adjustments", "")
