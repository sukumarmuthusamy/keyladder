"""Engine setup, migrations, and write_tx serialisation (BEGIN IMMEDIATE on SQLite, FOR UPDATE on
PostgreSQL)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from keyladder.db import migrate
from keyladder.db.engine import create_engine, create_sessionmaker
from keyladder.db.models import Base, Limit, Route, RouteCounter
from keyladder.db.tx import TransactionStateError, for_update, lock_rows_for_update, write_tx
from keyladder.ids import new_ulid

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
async def sqlite_engine(tmp_path: Path) -> AsyncEngine:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    await migrate.upgrade(engine)
    yield engine  # type: ignore[misc]
    await engine.dispose()


async def _schema_diff(engine: AsyncEngine) -> list[object]:
    async with engine.connect() as conn:
        return await conn.run_sync(
            lambda sc: compare_metadata(
                MigrationContext.configure(sc, opts={"compare_type": True}), Base.metadata
            )
        )


async def test_migration_upgrade_from_empty_db(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}")
    try:
        assert await migrate.current_revision(engine) is None
        await migrate.upgrade(engine)
        assert await migrate.current_revision(engine) == migrate.head_revision()
        assert await migrate.is_up_to_date(engine)
        assert await _schema_diff(engine) == []
        await migrate.upgrade(engine)  # idempotent
        async with engine.connect() as conn:
            tables = set(await conn.run_sync(lambda sc: inspect(sc).get_table_names()))
        assert {t.name for t in Base.metadata.sorted_tables} <= tables
    finally:
        await engine.dispose()


async def test_sqlite_pragmas(sqlite_engine: AsyncEngine) -> None:
    async with sqlite_engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(text("PRAGMA foreign_keys"))).scalar() == 1
        assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() >= 5000


async def test_constraints_enforced(sqlite_engine: AsyncEngine) -> None:
    maker = create_sessionmaker(sqlite_engine)
    with pytest.raises(IntegrityError):
        async with maker() as db, write_tx(db):
            db.add(
                Limit(
                    id=new_ulid(),
                    name="bad",
                    scope_type="gateway",
                    metric="requests",
                    window_kind="day",
                    timezone="UTC",
                    reset_offset_minutes=0,
                    cap=10,
                    reserve=11,
                    enabled=True,
                    source="user",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
    with pytest.raises(IntegrityError):  # FK enforcement (foreign_keys=ON)
        async with maker() as db, write_tx(db):
            db.add(RouteCounter(route_id="NO-SUCH-ROUTE", counter=0))


async def test_naive_datetime_rejected(sqlite_engine: AsyncEngine) -> None:
    maker = create_sessionmaker(sqlite_engine)
    with pytest.raises(Exception, match="naive datetime"):
        async with maker() as db, write_tx(db):
            db.add(
                Limit(
                    id=new_ulid(),
                    name="n",
                    scope_type="gateway",
                    metric="requests",
                    window_kind="day",
                    cap=1,
                    created_at=datetime(2026, 1, 1),
                    updated_at=NOW,
                )
            )


async def test_write_tx_requires_idle_session(sqlite_engine: AsyncEngine) -> None:
    maker = create_sessionmaker(sqlite_engine)
    async with maker() as db:
        await db.execute(text("SELECT 1"))
        with pytest.raises(TransactionStateError):
            async with write_tx(db):
                pass


async def _counter_workload(engine: AsyncEngine, workers: int, *, use_write_tx: bool) -> tuple[int, int]:
    """Concurrent read-modify-write increments; returns (final counter, failures)."""
    maker = create_sessionmaker(engine)
    route_id = new_ulid()
    async with maker() as db, write_tx(db):
        db.add(
            Route(
                id=route_id,
                name=f"r-{route_id}",
                description="",
                enabled=True,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await db.flush()
        db.add(RouteCounter(route_id=route_id, counter=0))
    failures = 0

    async def increment() -> None:
        nonlocal failures
        try:
            async with maker() as db:
                if use_write_tx:
                    async with write_tx(db):
                        stmt = for_update(select(RouteCounter).where(RouteCounter.route_id == route_id), db)
                        row = (await db.execute(stmt)).scalar_one()
                        value = row.counter
                        await asyncio.sleep(0.01)  # widen the race window
                        row.counter = value + 1
                else:
                    async with db.begin():
                        value = (
                            await db.execute(
                                select(RouteCounter.counter).where(RouteCounter.route_id == route_id)
                            )
                        ).scalar_one()
                        await asyncio.sleep(0.01)
                        await db.execute(
                            text("UPDATE route_counters SET counter = :v WHERE route_id = :id"),
                            {"v": value + 1, "id": route_id},
                        )
        except OperationalError:
            failures += 1

    await asyncio.gather(*(increment() for _ in range(workers)))
    async with maker() as db:
        final = (
            await db.execute(select(RouteCounter.counter).where(RouteCounter.route_id == route_id))
        ).scalar_one()
    return final, failures


async def test_begin_immediate_serializes_writers(sqlite_engine: AsyncEngine) -> None:
    final, failures = await _counter_workload(sqlite_engine, 12, use_write_tx=True)
    assert failures == 0
    assert final == 12


async def test_without_write_tx_updates_are_lost_or_fail(sqlite_engine: AsyncEngine) -> None:
    """Control: plain deferred transactions interleave, so the same workload loses updates or errors."""
    final, failures = await _counter_workload(sqlite_engine, 12, use_write_tx=False)
    assert final + failures < 12 or failures > 0


async def test_begin_immediate_is_emitted(sqlite_engine: AsyncEngine) -> None:
    statements: list[str] = []
    from sqlalchemy import event

    def record(conn, cursor, statement, *args):  # type: ignore[no-untyped-def]
        statements.append(statement)

    event.listen(sqlite_engine.sync_engine, "before_cursor_execute", record)
    try:
        maker = create_sessionmaker(sqlite_engine)
        async with maker() as db, write_tx(db):
            await db.execute(text("SELECT 1"))
        async with maker() as db:
            await db.execute(text("SELECT 1"))
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", record)
    assert "BEGIN IMMEDIATE" in statements
    assert statements.count("BEGIN") >= 1


async def test_second_writer_waits_for_first(sqlite_engine: AsyncEngine) -> None:
    maker = create_sessionmaker(sqlite_engine)
    order: list[str] = []
    first_has_lock = asyncio.Event()

    async def first() -> None:
        async with maker() as db, write_tx(db):
            order.append("first-start")
            first_has_lock.set()
            await asyncio.sleep(0.2)
            order.append("first-end")

    async def second() -> None:
        await first_has_lock.wait()
        async with maker() as db, write_tx(db):
            order.append("second-start")

    await asyncio.gather(first(), second())
    assert order == ["first-start", "first-end", "second-start"]


@pytest.mark.postgres
async def test_postgres_migration_and_for_update(pg_clean_url: str) -> None:
    engine = create_engine(pg_clean_url)
    try:
        await migrate.upgrade(engine)
        assert await _schema_diff(engine) == []
        final, failures = await _counter_workload(engine, 12, use_write_tx=True)
        assert (final, failures) == (12, 0)
    finally:
        await engine.dispose()


async def test_lock_rows_for_update_orders_by_id(sqlite_engine: AsyncEngine) -> None:
    maker = create_sessionmaker(sqlite_engine)
    ids = sorted(new_ulid() for _ in range(3))
    async with maker() as db, write_tx(db):
        for i, ident in enumerate(ids):
            db.add(
                Limit(
                    id=ident,
                    name=f"l{i}",
                    scope_type="gateway",
                    metric="requests",
                    window_kind="day",
                    cap=10,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
    async with maker() as db, write_tx(db):
        rows = await lock_rows_for_update(db, Limit, [*reversed(ids), ids[0]])
        assert [r.id for r in rows] == ids
