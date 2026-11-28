"""Refuse to use a master key the database no longer names (final review F4).

``keyladder rotate-master-key`` re-wraps every data key and moves the database canary to the new key. A
server that was left running still holds the old key in memory: it can no longer decrypt anything, and a
credential it writes would be wrapped with a key the database no longer names (lost after the restart).

* :func:`ensure_master_key_current` compares the database canary with the in-memory key. The routing
  snapshot calls it on every rebuild, so traffic fails with ``503 master_key_rotated`` ("restart
  Keyladder") instead of a generic upstream failure.
* A ``before_flush`` listener checks every credential row whose wrapped data key is being written (insert,
  secret replacement) against ``master_key_state.kek_id`` **inside the writing transaction**, after taking
  a share lock on that row on PostgreSQL (SQLite writers are already serialised by ``BEGIN IMMEDIATE``).
  Rotation takes the same row ``FOR UPDATE`` before it reads the credentials, so a write either commits
  before the rotation reads (and is re-wrapped) or sees the new key id and is refused. A transaction that
  itself writes ``master_key_state`` (rotation, first start) is checked against its own pending row.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, UOWTransaction

from keyladder.db.models import Credential, MasterKeyState
from keyladder.errors import ErrorCode, GatewayError
from keyladder.security.crypto import MasterKey, verify_canary

ROTATED_CODE = ErrorCode.master_key_rotated
ROTATED_MESSAGE = (
    "the master key was rotated while Keyladder was running; restart Keyladder to load the new key"
)


class MasterKeyRotatedError(GatewayError):
    def __init__(self) -> None:
        super().__init__(ROTATED_CODE, ROTATED_MESSAGE, 503)


def _state_query(dialect: str) -> Any:
    stmt = select(MasterKeyState.kek_id, MasterKeyState.canary_ciphertext, MasterKeyState.canary_nonce).where(
        MasterKeyState.id == 1
    )
    return stmt.with_for_update(read=True) if dialect == "postgresql" else stmt


async def ensure_master_key_current(db: AsyncSession, master: MasterKey) -> None:
    """Raise :class:`MasterKeyRotatedError` unless the database canary verifies with ``master``.

    A database without a key state (never initialised) passes: there is nothing to compare with."""
    row = (await db.execute(_state_query(db.get_bind().dialect.name))).one_or_none()
    if row is None:
        return
    kek_id, ciphertext, nonce = row
    if kek_id != master.kek_id or not verify_canary(master, ciphertext, nonce):
        raise MasterKeyRotatedError()


def _wraps_secret(obj: Any, new: bool) -> bool:
    if not isinstance(obj, Credential):
        return False
    if new:
        return True
    attrs = inspect(obj).attrs
    return bool(attrs.wrapped_dek.history.has_changes() or attrs.kek_id.history.has_changes())


@event.listens_for(Session, "before_flush")
def _guard_credential_writes(session: Session, flush_context: UOWTransaction, instances: Any) -> None:
    rows = [o for o in session.new if _wraps_secret(o, True)]
    rows += [o for o in session.dirty if _wraps_secret(o, False)]
    if not rows:
        return
    pending = [o for o in (*session.new, *session.dirty) if isinstance(o, MasterKeyState)]
    if pending:
        current: str | None = pending[0].kek_id
    else:
        found = session.connection().execute(_state_query(session.get_bind().dialect.name)).one_or_none()
        current = found[0] if found is not None else None
    if current is None:
        return
    if any(row.kek_id != current for row in rows):
        raise MasterKeyRotatedError()


__all__ = ["ROTATED_CODE", "MasterKeyRotatedError", "ensure_master_key_current"]
