"""Master key rotation.

:func:`rewrap_all` is the database step: inside one write transaction it verifies the old key against the
canary, decrypts every credential with the old key (self-test), re-wraps each data key under the new key,
verifies the re-wrapped secret decrypts to the same plaintext, recomputes fingerprints and replaces the
canary. Any failure rolls back everything.

:func:`rotate_master_key` adds the operational steps: a pre-rotation backup, and safe key-file handling
(write ``master.key.new`` first, commit the database, then keep ``master.key.bak-<ts>`` and promote the new
file). If the process dies between commit and promotion, startup promotes the pending file after verifying
it against the database (see :mod:`keyladder.security.master_key`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from keyladder.clock import Clock
from keyladder.db.config_version import bump
from keyladder.db.models import Credential, MasterKeyState
from keyladder.db.tx import for_update, write_tx
from keyladder.security.crypto import (
    EncryptedSecret,
    MasterKey,
    MasterKeyError,
    SecretDecryptError,
    decrypt_secret,
    make_canary,
    rewrap_secret,
    secret_fingerprint,
    verify_canary,
)
from keyladder.security.fs import fsync_dir
from keyladder.security.master_key import PENDING_SUFFIX, LoadedMasterKey, write_key_file
from keyladder.services.audit import CLI, record_audit
from keyladder.services.backup import BACKUP_SUFFIX, create_backup

log = logging.getLogger("keyladder.key_rotation")


class RotationError(RuntimeError):
    pass


@dataclass(frozen=True)
class RotationReport:
    old_kek_id: str
    new_kek_id: str
    credentials: int
    backup_path: Path
    key_path: Path
    key_backup_path: Path | None


async def rewrap_all(
    maker: async_sessionmaker[AsyncSession], old: MasterKey, new: MasterKey, *, clock: Clock
) -> int:
    if old.kek_id == new.kek_id:
        raise RotationError("the new master key is identical to the current one")
    async with maker() as db, write_tx(db):
        # Lock order (final review F4/F5): config_state, then master_key_state, then the credentials. A
        # concurrent credential write takes the same two locks first (bump, then the key guard's share
        # lock), so it either commits before the rows below are read or sees the new key id and is refused.
        await bump(db)
        state = (
            await db.execute(for_update(select(MasterKeyState).where(MasterKeyState.id == 1), db))
        ).scalar_one_or_none()
        if (
            state is None
            or state.kek_id != old.kek_id
            or not verify_canary(old, state.canary_ciphertext, state.canary_nonce)
        ):
            raise RotationError("the current master key does not match the database; nothing was changed")
        rows = (await db.execute(select(Credential).order_by(Credential.id))).scalars().all()
        for row in rows:
            enc = EncryptedSecret(
                row.secret_ciphertext, row.secret_nonce, row.wrapped_dek, row.dek_nonce, row.kek_id
            )
            try:
                plaintext = decrypt_secret(
                    old,
                    enc,
                    credential_id=row.id,
                    provider_slug=row.provider_slug,
                    version=row.secret_version,
                )
                rewrapped = rewrap_secret(old, new, enc, credential_id=row.id, version=row.secret_version)
                check = decrypt_secret(
                    new,
                    rewrapped,
                    credential_id=row.id,
                    provider_slug=row.provider_slug,
                    version=row.secret_version,
                )
            except SecretDecryptError as exc:
                raise RotationError(
                    f"credential {row.id} failed the decrypt self-test; nothing was changed"
                ) from exc
            if check != plaintext:
                raise RotationError(
                    f"credential {row.id} failed post-rotation verification; nothing was changed"
                )
            row.wrapped_dek = rewrapped.wrapped_dek
            row.dek_nonce = rewrapped.dek_nonce
            row.kek_id = rewrapped.kek_id
            row.secret_fingerprint = secret_fingerprint(new, plaintext)
        ciphertext, nonce = make_canary(new)
        state.kek_id = new.kek_id
        state.canary_ciphertext = ciphertext
        state.canary_nonce = nonce
        state.rotated_at = clock.now()
        await record_audit(
            db,
            CLI,
            "master_key.rotate",
            "master_key",
            None,
            clock=clock,
            details={"old_kek_id": old.kek_id, "new_kek_id": new.kek_id, "credentials": len(rows)},
        )
        return len(rows)


async def rotate_master_key(
    engine: AsyncEngine,
    maker: async_sessionmaker[AsyncSession],
    current: LoadedMasterKey,
    new: MasterKey,
    *,
    key_file: Path,
    backups_dir: Path,
    clock: Clock,
    output_path: Path | None = None,
) -> RotationReport:
    """Rotate from ``current`` to ``new``.

    File-based keys: the key file is replaced (old copy kept as ``<file>.bak-<timestamp>``).
    Env-based keys: the new key is written to ``output_path`` (required, must not exist) and the operator
    must update ``KEYLADDER_MASTER_KEY`` before the next start.
    """
    stamp = clock.now().strftime("%Y%m%dT%H%M%S%fZ")
    if current.source == "env":
        if output_path is None:
            raise RotationError(
                "the master key comes from KEYLADDER_MASTER_KEY; pass an output file for the new key"
            )
        target = output_path
        pending = output_path
    else:
        target = current.path or key_file
        pending = target.with_name(target.name + PENDING_SUFFIX)
    if pending.exists():
        raise RotationError(f"{pending} already exists; remove it or finish the previous rotation first")
    # Step 1: logical backup of the database (sealed with the current key).
    backup = await create_backup(
        engine, maker, backups_dir / f"pre-rotation-{stamp}{BACKUP_SUFFIX}", clock=clock, master=current.key
    )
    # Step 2: durable copy of the current key, kept until the operator deletes it.
    key_backup: Path | None = None
    if current.source != "env" and target.exists():
        key_backup = target.with_name(f"{target.name}.bak-{stamp}")
        write_key_file(key_backup, current.key)
        fsync_dir(key_backup.parent)
    # Step 3: the new key is on disk (fsynced, directory fsynced) *before* the database commit.
    write_key_file(pending, new)
    fsync_dir(pending.parent)
    # Step 4: re-wrap and commit. Shielded so a cancellation cannot interrupt the commit half-way; on any
    # failure the database is re-read to learn whether the commit landed before touching the key file.
    task = asyncio.ensure_future(rewrap_all(maker, current.key, new, clock=clock))
    try:
        count = await asyncio.shield(task)
    except BaseException:
        if not task.done():
            with contextlib.suppress(BaseException):
                await task
        landed = await _committed_kek_id(maker)
        if landed == current.key.kek_id:
            pending.unlink(missing_ok=True)  # nothing changed: the new key was never used
        else:
            log.error(
                "master key rotation was interrupted after (or while) committing; the new key is kept at "
                "%s and will be promoted on the next start. Do not delete it.",
                pending,
                extra={"event": "rotation_interrupted"},
            )
        raise
    # Step 5: promote the new key file (atomic rename + directory fsync).
    if current.source != "env":
        pending.replace(target)
        fsync_dir(target.parent)
    return RotationReport(current.key.kek_id, new.kek_id, count, backup.path, target, key_backup)


async def _committed_kek_id(maker: async_sessionmaker[AsyncSession]) -> str | None:
    """The key id the database is wrapped under, or None if it cannot be read (keep files then)."""
    try:
        async with maker() as db:
            state = await db.get(MasterKeyState, 1)
            return state.kek_id if state is not None else None
    except Exception:
        return None


__all__ = ["MasterKeyError", "RotationError", "RotationReport", "rewrap_all", "rotate_master_key"]
