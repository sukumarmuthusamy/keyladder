"""Loading, generating and verifying the master key (fail closed, never wipe).

Sources, in order: ``KEYLADDER_MASTER_KEY`` (base64url, 32 bytes) then the key file
(``KEYLADDER_MASTER_KEY_FILE``, default ``DATA_DIR/master.key``). A key file is generated (0600) only when
the database has never been initialised with a key *and* holds no credentials. If the database was
initialised with a key and the configured key is missing or different, startup stops with a clear error;
nothing is deleted or re-encrypted.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.clock import Clock
from keyladder.db.models import Credential, MasterKeyState
from keyladder.db.tx import write_tx
from keyladder.security.crypto import MasterKey, MasterKeyError, make_canary, verify_canary
from keyladder.security.fs import ensure_private_dir, fsync_dir, is_group_or_world_accessible
from keyladder.settings import Settings

log = logging.getLogger("keyladder.security.master_key")

KeySource = Literal["env", "file", "generated"]
PENDING_SUFFIX = ".new"


@dataclass(frozen=True)
class LoadedMasterKey:
    key: MasterKey
    source: KeySource
    path: Path | None


def write_key_file(path: Path, key: MasterKey) -> None:
    """Create ``path`` with mode 0600 atomically; refuses to overwrite an existing file."""
    ensure_private_dir(path.parent, warn_if_open=False)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (key.to_b64() + "\n").encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)


def read_key_file(path: Path) -> MasterKey:
    if is_group_or_world_accessible(path):
        log.warning(
            "master key file is readable by group/others; run: chmod 600 %s",
            path,
            extra={"event": "key_perms"},
        )
    return MasterKey.from_b64(path.read_text(encoding="ascii"))


def configured_master_key(settings: Settings) -> LoadedMasterKey | None:
    """The master key from env or file, or ``None`` if neither is present."""
    if settings.master_key is not None:
        return LoadedMasterKey(MasterKey.from_b64(settings.master_key.get_secret_value()), "env", None)
    path = settings.resolved_master_key_file
    if path.exists():
        return LoadedMasterKey(read_key_file(path), "file", path)
    return None


def _announce_generated(path: Path) -> None:
    banner = "=" * 78
    log.warning(
        "%s\nGenerated a NEW master key at %s (mode 0600).\n"
        "BACK THIS FILE UP NOW and keep it separate from database backups.\n"
        "Without it, every stored provider credential is unrecoverable.\n%s",
        banner,
        path,
        banner,
        extra={"event": "master_key_generated"},
    )


async def _db_key_state(session: AsyncSession) -> tuple[MasterKeyState | None, int]:
    state = await session.get(MasterKeyState, 1)
    count = (await session.execute(select(func.count()).select_from(Credential))).scalar_one()
    return state, int(count)


def _try_promote_pending(settings: Settings, state: MasterKeyState) -> LoadedMasterKey | None:
    """Finish an interrupted file-based rotation: the DB already uses the pending ``.new`` key."""
    if settings.master_key is not None:
        return None
    path = settings.resolved_master_key_file
    pending = path.with_name(path.name + PENDING_SUFFIX)
    if not pending.exists():
        return None
    candidate = read_key_file(pending)
    if candidate.kek_id != state.kek_id or not verify_canary(
        candidate, state.canary_ciphertext, state.canary_nonce
    ):
        return None
    if path.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        path.replace(path.with_name(f"{path.name}.bak-interrupted-{stamp}"))
    pending.replace(path)
    fsync_dir(path.parent)
    log.warning(
        "completed an interrupted master key rotation: promoted %s", path, extra={"event": "key_promoted"}
    )
    return LoadedMasterKey(candidate, "file", path)


def _set_aside_stale_pending(settings: Settings) -> None:
    """A ``.new`` key that the database does not use is left from a rotation that never committed. It is
    renamed (never deleted) so the next rotation can proceed."""
    if settings.master_key is not None:
        return
    path = settings.resolved_master_key_file
    pending = path.with_name(path.name + PENDING_SUFFIX)
    if pending.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        stale = pending.with_name(f"{pending.name}.stale-{stamp}")
        pending.replace(stale)
        log.warning(
            "found an unused pending master key from an incomplete rotation; kept it as %s",
            stale,
            extra={"event": "key_pending_stale"},
        )


async def load_and_verify_master_key(
    settings: Settings, maker: async_sessionmaker[AsyncSession], clock: Clock
) -> LoadedMasterKey:
    """Resolve the master key for this database, generating one only for a brand-new installation."""
    async with maker() as session, write_tx(session):
        state, credential_count = await _db_key_state(session)
        loaded = configured_master_key(settings)
        if state is None:
            if credential_count:
                raise MasterKeyError(
                    "master_key_mismatch",
                    "database holds encrypted credentials but no master key record; refusing to continue",
                )
            if loaded is None:
                path = settings.resolved_master_key_file
                key = MasterKey.generate()
                write_key_file(path, key)
                _announce_generated(path)
                loaded = LoadedMasterKey(key, "generated", path)
            ciphertext, nonce = make_canary(loaded.key)
            session.add(
                MasterKeyState(
                    id=1,
                    kek_id=loaded.key.kek_id,
                    canary_ciphertext=ciphertext,
                    canary_nonce=nonce,
                    created_at=clock.now(),
                )
            )
            return loaded
        if loaded is not None and loaded.key.kek_id == state.kek_id:
            if not verify_canary(loaded.key, state.canary_ciphertext, state.canary_nonce):
                raise MasterKeyError(
                    "master_key_mismatch", "master key failed verification against the database"
                )
            _set_aside_stale_pending(settings)
            return loaded
        promoted = _try_promote_pending(settings, state)
        if promoted is not None:
            return promoted
        if loaded is None:
            raise MasterKeyError(
                "master_key_missing",
                f"no master key found (KEYLADDER_MASTER_KEY unset and {settings.resolved_master_key_file} "
                f"missing) but the database was initialised with key id {state.kek_id}. Restore the key file "
                "from your backup or set KEYLADDER_MASTER_KEY. Nothing was changed.",
            )
        raise MasterKeyError(
            "master_key_mismatch",
            f"the configured master key (id {loaded.key.kek_id}) is not the key this database uses "
            f"(id {state.kek_id}). Nothing was changed.",
        )
