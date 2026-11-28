"""N2 (review 3): implausible upstream usage must never poison admission; ledger amounts are bounded."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from keyladder.db.models import AuditEvent, UsageEntry
from keyladder.db.tx import write_tx
from keyladder.ids import new_ulid
from keyladder.quota.admission import MAX_COST_MICRO_PER_ROW, MAX_TOKENS_PER_ROW
from tests.integration.conftest import ladder_doc
from tests.integration.harness import Harness

HUGE = 2**62
BODY = {"model": "auto", "messages": [{"role": "user", "content": "x"}]}


def _completion(prompt: int, completion: int = 1) -> dict[str, Any]:
    return {
        "id": "chatcmpl-x",
        "object": "chat.completion",
        "created": 1,
        "model": "mock-text",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }


async def _setup(h: Harness) -> None:
    await h.apply(ladder_doc())
    token, _ = await h.create_key("app")
    h.keys["app"] = token


async def test_implausible_upstream_usage_is_clamped(hb: Harness) -> None:
    h = hb
    await _setup(h)
    for _ in range(2):
        h.queue("gemini", "mock-text", {"status": 200, "json": _completion(HUGE, HUGE)})
        r = await h.chat(h.keys["app"], BODY)
        assert r.status_code == 200, r.text
        assert "usage_clamped" in r.headers.get("x-keyladder-adjustments", "")
    rows = await h.ledger()
    assert len(rows) == 2
    for row in rows:
        assert row.state == "settled" and row.usage_confidence == "estimated"
        assert 0 < row.settled_input_tokens <= MAX_TOKENS_PER_ROW
        assert 0 < row.settled_output_tokens <= MAX_TOKENS_PER_ROW
        assert row.note and "implausible_usage" in row.note
    trace = (await h.traces())[0]
    assert any("usage_clamped:input_tokens" in a["adjustments"] for a in trace.decision["attempts"])
    # gateway-wide token limits keep working for everyone (no overflow, no 503)
    await h.apply(
        {
            "limits": [
                {
                    "name": "tok-in",
                    "scope_type": "gateway",
                    "metric": "input_tokens",
                    "window_kind": "day",
                    "cap": 2**62,
                },
                {
                    "name": "tok-total",
                    "scope_type": "gateway",
                    "metric": "total_tokens",
                    "window_kind": "none",
                    "cap": 2**62,
                },
            ]
        }
    )
    other, _ = await h.create_key("other")
    r = await h.chat(other, BODY)
    assert r.status_code == 200, r.text
    admin = await h.admin()
    assert (await admin.get("/admin/api/usage/summary?group_by=project")).status_code == 200
    assert (await admin.get("/admin/api/usage/limits")).status_code == 200


async def test_ledger_rows_have_check_constraints(hb: Harness) -> None:
    h = hb
    for column, value in (
        ("settled_input_tokens", HUGE),
        ("reserved_output_tokens", MAX_TOKENS_PER_ROW + 1),
        ("settled_cost_micro", MAX_COST_MICRO_PER_ROW + 1),
        ("settled_requests", -1),
    ):
        with pytest.raises(IntegrityError):
            async with h.maker() as db, write_tx(db):
                db.add(
                    UsageEntry(
                        id=new_ulid(),
                        request_id="req_x",
                        kind="adjustment",
                        state="settled",
                        created_at=h.clock.now(),
                        usage_confidence="observed",
                        **{column: value},
                    )
                )


async def test_many_max_rows_never_overflow_sums(hb: Harness) -> None:
    h = hb
    await _setup(h)
    async with h.maker() as db, write_tx(db):
        for _ in range(40):
            db.add(
                UsageEntry(
                    id=new_ulid(),
                    request_id="req_x",
                    kind="adjustment",
                    state="settled",
                    created_at=h.clock.now(),
                    usage_confidence="observed",
                    provider_slug="gemini",
                    settled_input_tokens=MAX_TOKENS_PER_ROW,
                    settled_output_tokens=MAX_TOKENS_PER_ROW,
                    settled_cost_micro=MAX_COST_MICRO_PER_ROW,
                )
            )
    await h.apply(
        {
            "limits": [
                {
                    "name": "total",
                    "scope_type": "provider",
                    "scope": "gemini",
                    "metric": "total_tokens",
                    "window_kind": "none",
                    "cap": 2**62,
                },
                {
                    "name": "cost",
                    "scope_type": "gateway",
                    "metric": "cost_micro_usd",
                    "window_kind": "none",
                    "cap": 2**62,
                },
            ]
        }
    )
    r = await h.chat(h.keys["app"], BODY)
    assert r.status_code == 200, r.text


async def test_reservation_amounts_are_bounded(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], {**BODY, "max_tokens": 2**50})
    assert r.status_code in (200, 400), r.text  # never a 500/503 from a CHECK violation
    for row in await h.ledger():
        assert row.reserved_output_tokens <= MAX_TOKENS_PER_ROW


async def test_resolve_amounts_bounded_and_settled_rows_repairable(ladder: Harness) -> None:
    h = ladder
    assert (await h.chat(h.keys["app"], BODY)).status_code == 200
    row = (await h.ledger())[0]
    admin = await h.admin()
    for amount in (2**62, 2**64):
        r = await admin.post(
            f"/admin/api/ledger/{row.id}/resolve", json={"action": "settle", "input_tokens": amount}
        )
        assert r.status_code == 400, r.text
    # owner repair of a (settled) bad row within the bounds, audited
    r = await admin.post(
        f"/admin/api/ledger/{row.id}/resolve",
        json={"action": "settle", "input_tokens": 5, "output_tokens": 6, "cost_micro": 0, "note": "fix"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["settled_input_tokens"] == 5 and r.json()["state"] == "settled"
    async with h.maker() as db:
        audit = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "ledger.resolve")))
            .scalars()
            .all()
        )
    assert len(audit) == 1 and audit[0].details["from"] == "settled"
