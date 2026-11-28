"""Write transactions.

``async with write_tx(session):`` opens a transaction that already holds the database write lock on
SQLite (``BEGIN IMMEDIATE``), so read-check-write sequences (admission, counters, uniqueness checks) cannot
interleave with another writer and never fail half-way with a lock-upgrade ``SQLITE_BUSY``. Concurrent
writers queue on SQLite's ``busy_timeout``.

On PostgreSQL it begins an ordinary READ COMMITTED transaction; callers that need serialisation lock rows
with ``SELECT … FOR UPDATE`` (see :func:`lock_rows_for_update`) in a canonical (ascending id) order.

The context commits on normal exit and rolls back on exception.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.db.engine import WRITE_LOCK_OPTION


class TransactionStateError(RuntimeError):
    """Raised when write_tx is entered on a session that already has an open transaction."""


#: PostgreSQL SQLSTATE for "deadlock detected" (the server aborted this transaction to break a cycle).
DEADLOCK_SQLSTATE = "40P01"


def is_deadlock(exc: BaseException) -> bool:
    """True if ``exc`` (a SQLAlchemy ``DBAPIError`` or the driver error) is a PostgreSQL deadlock abort."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attr in ("sqlstate", "pgcode"):
            if getattr(current, attr, None) == DEADLOCK_SQLSTATE:
                return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


def dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return bind.dialect.name


@asynccontextmanager
async def write_tx(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Begin a write transaction on ``session`` (which must not already be in a transaction)."""
    if session.in_transaction():
        raise TransactionStateError(
            "write_tx() needs a session without an open transaction; commit or roll back first "
            "(on SQLite the write lock can only be taken when the transaction begins)"
        )
    async with session.begin():
        # Procure the connection now so the BEGIN (IMMEDIATE on SQLite) is emitted up front.
        await session.connection(execution_options={WRITE_LOCK_OPTION: True})
        yield session


def for_update(stmt: Select[Any], session: AsyncSession) -> Select[Any]:
    """Add ``FOR UPDATE`` on dialects that support it (SQLite already holds the write lock)."""
    if dialect_name(session) == "postgresql":
        return stmt.with_for_update()
    return stmt


async def lock_rows_for_update[T](session: AsyncSession, model: type[T], ids: Sequence[str]) -> list[T]:
    """Lock rows of ``model`` by primary key in ascending id order and return them in that order."""
    ordered = sorted(set(ids))
    if not ordered:
        return []
    pk = model.id  # type: ignore[attr-defined]
    stmt = select(model).where(pk.in_(ordered)).order_by(pk)
    result = await session.execute(for_update(stmt, session))
    return list(result.scalars().all())
