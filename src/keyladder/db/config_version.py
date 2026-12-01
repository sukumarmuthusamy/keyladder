"""Configuration version: bumped in the same transaction as every routing-relevant write.

Request paths cache the configuration part of the routing snapshot keyed by ``config_state.version`` and
re-read only that one row per request (``keyladder.services.snapshot.SnapshotCache``). Because the version
lives in the database, every process and worker sharing it sees a change on its very next request.

The bump is automatic, via SQLAlchemy session events registered on the global ``Session`` class:

* **flush** (``db.add``/ORM attribute changes/``db.delete``): a new or deleted row of a routing table, or a
  dirty row whose changed attributes include a non-volatile column, bumps the version at the start of the
  flush (``before_flush``), before the flush's own statements, inside the same transaction;
* **ORM-enabled bulk statements** (``db.execute(update(Model)…)``/``delete``/``insert``) on a routing table
  bump before the statement runs, unless the statement carries ``execution_options(keyladder_volatile=True)``
  (used only for columns that never affect routing, e.g. ``credentials.last_used_at``).

**One lock order** (final review F5): both styles bump *before* writing any routing row, so every
bumping transaction takes the ``config_state`` row lock first. With the old flush-then-bump order, a flush
(``UPDATE credentials`` then the bump) and a bulk statement (bump then ``UPDATE credentials``) could take
the two row locks in opposite orders and deadlock on PostgreSQL. A side effect is that routing writers are
serialised on that row, which is fine for admin traffic and rare health writes.

Writes that bypass the ORM session (``backup restore`` on a raw connection, migrations) must call
:func:`bump_on_connection` themselves. ``tests/integration/test_config_version.py`` fails if a mapped table is
not classified here, and checks that every routing table's writes bump.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction

#: Tables whose contents feed the cached routing configuration (or the request principal).
ROUTING_TABLES = frozenset(
    {
        "provider_configs",
        "quota_pools",
        "credentials",
        "models",
        "credential_models",
        "routes",
        "route_versions",
        "projects",
        "virtual_keys",
        "limits",
        "app_settings",
    }
)
#: Tables that never feed the cached configuration (read fresh per request, or not routing at all).
NON_ROUTING_TABLES = frozenset(
    {
        "owners",
        "sessions",
        "setup_tokens",
        "master_key_state",
        "audit_events",
        "usage_entries",
        "requests",
        "request_attempts",
        "trace_contents",  # opt-in captured content of traces; never routing
        "deployment_health",  # read fresh on every request
        "route_counters",  # read fresh on every request (round-robin)
        "eval_runs",
        "config_state",
    }
)
#: Columns of routing tables whose changes never affect routing (no bump; keeps hot paths cheap).
VOLATILE_COLUMNS: dict[str, frozenset[str]] = {
    "credentials": frozenset(
        {
            "last_used_at",
            "last_validated_at",
            "last_validation_result",
            "last_validation_detail",
            "last_error_class",
            "updated_at",
        }
    ),
    "virtual_keys": frozenset({"last_used_at", "updated_at"}),
    # a route draft is never routed (ADR 0010): saving or discarding one must not touch the routing cache
    "routes": frozenset({"draft_config", "draft_comment", "draft_updated_at", "draft_base_version"}),
}

VOLATILE_OPTION = "keyladder_volatile"
_BUMP_SQL = "UPDATE config_state SET version = version + 1 WHERE id = 1"


def _table_of(obj: Any) -> str | None:
    table = getattr(type(obj), "__tablename__", None)
    return table if isinstance(table, str) else None


def _dirty_is_relevant(obj: Any, table: str) -> bool:
    volatile = VOLATILE_COLUMNS.get(table, frozenset())
    state = inspect(obj)
    for attr in state.attrs:
        if attr.key in volatile:
            continue
        if attr.history.has_changes():
            return True
    return False


def needs_bump(session: Session) -> bool:
    for obj in (*session.new, *session.deleted):
        if _table_of(obj) in ROUTING_TABLES:
            return True
    for obj in session.dirty:
        table = _table_of(obj)
        if table in ROUTING_TABLES and _dirty_is_relevant(obj, table):
            return True
    return False


@event.listens_for(Session, "before_flush")
def _before_flush(session: Session, flush_context: UOWTransaction, instances: Any) -> None:
    # Bump first, before this flush writes any routing row: the config_state lock is always taken before
    # the routing rows' locks, the same order as the bulk path below (no lock-order inversion).
    if needs_bump(session):
        session.connection().execute(text(_BUMP_SQL))


@event.listens_for(Session, "do_orm_execute")
def _bulk(state: ORMExecuteState) -> None:
    if not (state.is_update or state.is_delete or state.is_insert):
        return
    if state.execution_options.get(VOLATILE_OPTION):
        return
    table = getattr(state.statement, "table", None)
    name = getattr(table, "name", None)
    if name in ROUTING_TABLES:
        state.session.connection().execute(text(_BUMP_SQL))


async def bump(db: AsyncSession) -> None:
    """Explicit bump: takes the ``config_state`` row lock first (rotation, see ``security.key_guard``)."""
    await db.execute(text(_BUMP_SQL))


def bump_on_connection(conn: Connection) -> None:
    """Explicit bump for writes that bypass the ORM session (e.g. backup restore)."""
    conn.execute(text(_BUMP_SQL))


async def current_version(db: AsyncSession) -> int:
    value = (await db.execute(text("SELECT version FROM config_state WHERE id = 1"))).scalar_one_or_none()
    return int(value) if value is not None else 0
