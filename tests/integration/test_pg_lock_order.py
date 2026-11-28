"""Final review F5: one lock order for the two config-version bump styles.

The flush path (an ORM change to a routing row, e.g. ``health_store.record_failure`` quarantining a
credential) used to write the row first and bump ``config_state`` in ``after_flush``; the bulk path (e.g.
``DELETE /admin/api/pools/{id}`` running ``update(Credential).where(pool_id=…)``) bumps first. On PostgreSQL
the two took the same row locks in opposite orders and could deadlock (``final-repro/pg_lock_order.py``).

These tests capture the write statements the real code emits for both paths, check that both take the
``config_state`` lock first, and replay them on two connections with the review's interleaving: the
replay used to deadlock and now completes. A control replays the old order and must deadlock, which also
checks that :func:`keyladder.db.tx.is_deadlock` recognises PostgreSQL's error.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from keyladder.db import migrate
from keyladder.db.engine import create_engine, create_sessionmaker
from keyladder.db.models import Credential, QuotaPool
from keyladder.db.tx import is_deadlock, write_tx

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 11, 28, tzinfo=UTC)
Statement = tuple[str, Any]


@pytest.fixture
async def engine(pg_clean_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_engine(pg_clean_url)
    await migrate.upgrade(eng)
    maker = create_sessionmaker(eng)
    async with maker() as db, write_tx(db):
        db.add(QuotaPool(id="P1", name="pool", provider_slug="groq", created_at=NOW, updated_at=NOW))
        await db.flush()  # no ORM relationship orders the two inserts
        db.add(
            Credential(
                id="C1",
                provider_slug="groq",
                name="c",
                pool_id="P1",
                secret_ciphertext=b"\x00",
                secret_nonce=b"\x00",
                wrapped_dek=b"\x00",
                dek_nonce=b"\x00",
                kek_id="k",
                secret_fingerprint="f",
                secret_updated_at=NOW,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    yield eng
    await eng.dispose()


async def _capture_writes(eng: AsyncEngine, run: Any) -> list[Statement]:
    """Run ``run(maker)`` and return its UPDATE/INSERT/DELETE statements in execution order. The
    transaction is rolled back afterwards, so the seed data stays as it was."""
    captured: list[Statement] = []

    def listener(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if statement.lstrip().split(" ", 1)[0].upper() in ("UPDATE", "INSERT", "DELETE"):
            captured.append((statement, parameters))

    maker = create_sessionmaker(eng)
    event.listen(eng.sync_engine, "before_cursor_execute", listener)
    try:
        async with maker() as db:
            await db.begin()
            await run(db)
            await db.flush()
            await db.rollback()
    finally:
        event.remove(eng.sync_engine, "before_cursor_execute", listener)
    return captured


async def _flush_path(db: Any) -> None:
    # what health_store.record_failure does to the credential row (quarantine)
    cred = await db.get(Credential, "C1")
    cred.health_state = "quarantined"
    cred.last_error_class = "auth_failed"


async def _bulk_path(db: Any) -> None:
    # what DELETE /admin/api/pools/{id} does before deleting the pool
    await db.execute(update(Credential).where(Credential.pool_id == "P1").values(pool_id=None))


def _tables(statements: list[Statement]) -> list[str]:
    out = []
    for sql, _ in statements:
        words = sql.split()
        out.append(words[1] if words[0].upper() == "UPDATE" else words[2])
    return out


async def _replay(eng: AsyncEngine, a: list[Statement], b: list[Statement]) -> dict[str, str]:
    """The review's interleaving: B runs its first statement, A runs (and may block), then B continues."""
    conn_b = await eng.connect()
    conn_a = await eng.connect()
    outcome: dict[str, str] = {}
    try:
        await conn_b.begin()
        await conn_a.begin()
        await conn_b.exec_driver_sql(*b[0])

        async def run_a() -> None:
            for stmt in a:
                await conn_a.exec_driver_sql(*stmt)
            await conn_a.commit()

        task_a = asyncio.create_task(run_a())
        await asyncio.sleep(0.3)  # A is now waiting on a lock B holds
        try:
            for stmt in b[1:]:
                await asyncio.wait_for(conn_b.exec_driver_sql(*stmt), 10)
            await conn_b.commit()
            outcome["B"] = "ok"
        except DBAPIError as exc:
            outcome["B"] = "deadlock" if is_deadlock(exc) else type(exc).__name__
            await conn_b.rollback()
        try:
            await asyncio.wait_for(task_a, 10)
            outcome["A"] = "ok"
        except DBAPIError as exc:
            outcome["A"] = "deadlock" if is_deadlock(exc) else type(exc).__name__
            await conn_a.rollback()
    finally:
        await conn_a.close()
        await conn_b.close()
    return outcome


async def test_both_bump_styles_lock_config_state_first(engine: AsyncEngine) -> None:
    flush = await _capture_writes(engine, _flush_path)
    bulk = await _capture_writes(engine, _bulk_path)
    assert _tables(flush) == ["config_state", "credentials"]
    assert _tables(bulk) == ["config_state", "credentials"]


async def test_replay_of_the_review_interleaving_no_longer_deadlocks(engine: AsyncEngine) -> None:
    flush = await _capture_writes(engine, _flush_path)
    bulk = await _capture_writes(engine, _bulk_path)
    assert await _replay(engine, a=bulk, b=flush) == {"B": "ok", "A": "ok"}


async def test_control_the_old_flush_order_deadlocks(engine: AsyncEngine) -> None:
    flush = await _capture_writes(engine, _flush_path)
    bulk = await _capture_writes(engine, _bulk_path)
    old_flush = list(reversed(flush))  # the old after_flush bump: row first, then config_state
    outcome = await _replay(engine, a=bulk, b=old_flush)
    assert sorted(outcome.values()) == ["deadlock", "ok"]
