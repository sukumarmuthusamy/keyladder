"""Alembic environment. Migrations always run on a connection handed in by
:mod:`keyladder.db.migrate` (``config.attributes["connection"]``) so that the same code path is used by the
server's startup auto-migration and by ``keyladder migrate``."""

from __future__ import annotations

from alembic import context
from sqlalchemy.engine import Connection

from keyladder.db.models import Base

config = context.config
target_metadata = Base.metadata


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run() -> None:
    connection = config.attributes.get("connection")
    if connection is None:
        raise RuntimeError(
            "Keyladder migrations must be run through `keyladder migrate` (keyladder.db.migrate), "
            "not the bare alembic CLI"
        )
    _run(connection)


if context.is_offline_mode():
    raise RuntimeError("offline (SQL script) migrations are not supported")
run()
