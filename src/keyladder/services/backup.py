"""Logical, dialect-independent backups.

A backup is a zip archive::

    manifest.json        format, schema revision, kek id, per-table row counts + SHA-256, column kinds
    tables/<name>.jsonl  one JSON object per row, in primary-key order

All tables are read inside one read transaction (a WAL snapshot on SQLite, REPEATABLE READ on PostgreSQL),
so the copy is consistent. Provider secrets stay encrypted; **the master key is never included**.

The manifest (which carries every table's SHA-256) is authenticated with HMAC-SHA256 under a key derived
from the master key (HKDF label ``backup-mac``). Restore therefore needs the right master key and refuses
an archive whose manifest, members or MAC were changed: an attacker who can write a backup file cannot
plant owners, sessions, keys or provider overrides (security review F5). Restore also verifies the
canary and every credential, refuses more than one owner row, and revokes every restored session and
unused setup token.

Restore is atomic (F6): dropping the old schema, migrating to the backup's revision, inserting every row
and upgrading to head all happen in **one transaction on one connection** (SQLite and PostgreSQL both have
transactional DDL). Any failure rolls back to the untouched original. With ``force`` and a non-empty
target, a pre-restore backup of the target is written first.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Literal

from sqlalchemy import Column, LargeBinary, MetaData, Table, func, insert, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.types import JSON, DateTime, TypeEngine

from keyladder import __version__
from keyladder.clock import Clock
from keyladder.db import migrate
from keyladder.db.engine import WRITE_LOCK_OPTION, create_sessionmaker
from keyladder.db.models import Base
from keyladder.db.types import JSONType, UTCDateTime
from keyladder.security.crypto import (
    EncryptedSecret,
    MasterKey,
    SecretDecryptError,
    decrypt_secret,
    verify_canary,
)
from keyladder.security.fs import ensure_private_dir

FORMAT = "keyladder-backup"
FORMAT_VERSION = 2
ColumnKind = Literal["datetime", "bytes", "json", "plain"]
#: ``config_state`` is runtime cache-invalidation state, not data: never backed up; restore bumps it.
_SKIP_TABLES = frozenset({"alembic_version", "config_state"})


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    schema_revision: str
    kek_id: str | None
    row_counts: dict[str, int]
    created_at: datetime


def _kind(type_: TypeEngine[Any]) -> ColumnKind:
    if isinstance(type_, (UTCDateTime, DateTime)):
        return "datetime"
    if isinstance(type_, LargeBinary):
        return "bytes"
    if isinstance(type_, JSON) or type_ is JSONType:
        return "json"
    impl = getattr(type_, "impl", None)
    if isinstance(impl, JSON):
        return "json"
    return "plain"


def _encode(value: Any, kind: ColumnKind) -> Any:
    if value is None:
        return None
    if kind == "datetime":
        assert isinstance(value, datetime)
        return value.isoformat()
    if kind == "bytes":
        return base64.b64encode(bytes(value)).decode("ascii")
    return value


def _decode(value: Any, kind: ColumnKind) -> Any:
    if value is None:
        return None
    if kind == "datetime":
        return datetime.fromisoformat(value)
    if kind == "bytes":
        return base64.b64decode(value)
    return value


def _type_for(kind: ColumnKind) -> TypeEngine[Any] | None:
    types: dict[str, TypeEngine[Any]] = {
        "datetime": UTCDateTime(),
        "bytes": LargeBinary(),
        "json": JSON(none_as_null=True),
    }
    return types.get(kind)


def _tables() -> list[Table]:
    return [t for t in Base.metadata.sorted_tables if t.name not in _SKIP_TABLES]


def _mac_key(master: MasterKey) -> bytes:
    return master.derive("backup-mac")


def _canonical(manifest: dict[str, Any]) -> bytes:
    body = {k: v for k, v in manifest.items() if k != "mac"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def seal_manifest(manifest: dict[str, Any], master: MasterKey) -> dict[str, Any]:
    """Return ``manifest`` with its ``mac`` field set (HMAC-SHA256 over the canonical manifest)."""
    sealed = {k: v for k, v in manifest.items() if k != "mac"}
    sealed["mac"] = hmac.new(_mac_key(master), _canonical(sealed), hashlib.sha256).hexdigest()
    return sealed


def manifest_authentic(manifest: dict[str, Any], master: MasterKey) -> bool:
    mac = manifest.get("mac")
    if not isinstance(mac, str):
        return False
    expected = hmac.new(_mac_key(master), _canonical(manifest), hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac.encode("ascii", "replace"), expected.encode("ascii"))


def _create_exclusive(path: Path) -> int:
    ensure_private_dir(path.parent, warn_if_open=False)
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


async def create_backup(
    engine: AsyncEngine,
    maker: async_sessionmaker[AsyncSession],
    destination: Path,
    *,
    clock: Clock,
    master: MasterKey,
) -> BackupInfo:
    """Write a consistent backup archive to ``destination`` (refuses to overwrite)."""
    revision = await migrate.current_revision(engine)
    if revision is None:
        raise BackupError("database has no schema; nothing to back up")
    fd = _create_exclusive(destination)
    manifest_tables: dict[str, Any] = {}
    counts: dict[str, int] = {}
    kek_id: str | None = None
    try:
        with (
            os.fdopen(fd, "wb") as raw,
            zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as archive,
        ):
            async with maker() as session:
                conn = await session.connection(
                    execution_options={"isolation_level": "REPEATABLE READ"}
                    if engine.dialect.name == "postgresql"
                    else {}
                )
                for table in _tables():
                    kinds = {c.name: _kind(c.type) for c in table.columns}
                    pk = list(table.primary_key.columns)
                    rows = (await conn.execute(select(table).order_by(*pk))).mappings().all()
                    digest = hashlib.sha256()
                    with archive.open(f"tables/{table.name}.jsonl", "w") as member:
                        for row in rows:
                            line = (
                                json.dumps(
                                    {name: _encode(row[name], kinds[name]) for name in kinds},
                                    separators=(",", ":"),
                                    sort_keys=True,
                                ).encode("utf-8")
                                + b"\n"
                            )
                            digest.update(line)
                            member.write(line)
                    if table.name == "master_key_state" and rows:
                        kek_id = str(rows[0]["kek_id"])
                    counts[table.name] = len(rows)
                    manifest_tables[table.name] = {
                        "rows": len(rows),
                        "sha256": digest.hexdigest(),
                        "columns": kinds,
                    }
                await session.rollback()
            created = clock.now()
            manifest = {
                "format": FORMAT,
                "format_version": FORMAT_VERSION,
                "created_at": created.isoformat(),
                "app_version": __version__,
                "schema_revision": revision,
                "source_dialect": engine.dialect.name,
                "kek_id": kek_id,
                "table_order": [t.name for t in _tables()],
                "tables": manifest_tables,
                "note": "Provider secrets are encrypted. The master key is NOT included in this backup.",
            }
            sealed = seal_manifest(manifest, master)
            archive.writestr("manifest.json", json.dumps(sealed, indent=2, sort_keys=True))
    except BaseException:
        _remove(destination)
        raise
    return BackupInfo(destination, revision, kek_id, counts, created)


# --------------------------------------------------------------------------- restore


@dataclass(frozen=True)
class LoadedBackup:
    manifest: dict[str, Any]
    rows: dict[str, list[dict[str, Any]]]


def _read_member(archive: zipfile.ZipFile, name: str) -> IO[bytes]:
    try:
        return archive.open(name)
    except KeyError as exc:
        raise BackupError(f"backup is missing {name}") from exc


def read_backup(path: Path, master: MasterKey) -> LoadedBackup:
    """Read and authenticate an archive. The manifest MAC is checked before any table is parsed."""
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BackupError(f"cannot read backup archive: {exc}") from exc
    with archive:
        with _read_member(archive, "manifest.json") as member:
            manifest = json.loads(member.read())
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise BackupError("not a Keyladder backup")
        if manifest.get("format_version") != FORMAT_VERSION:
            raise BackupError(
                f"unsupported backup format version {manifest.get('format_version')!r} (expected "
                f"{FORMAT_VERSION}; older archives are not authenticated and cannot be restored)"
            )
        if not manifest_authentic(manifest, master):
            raise BackupError(
                f"backup authentication failed: the configured master key (id {master.kek_id}) does not "
                "match the backup, or the archive was modified"
            )
        rows: dict[str, list[dict[str, Any]]] = {}
        for name, meta in manifest["tables"].items():
            digest = hashlib.sha256()
            decoded: list[dict[str, Any]] = []
            kinds: dict[str, ColumnKind] = meta["columns"]
            with _read_member(archive, f"tables/{name}.jsonl") as member:
                for line in member:
                    digest.update(line)
                    raw = json.loads(line)
                    decoded.append({col: _decode(raw.get(col), kinds[col]) for col in kinds})
            if digest.hexdigest() != meta["sha256"] or len(decoded) != meta["rows"]:
                raise BackupError(
                    f"checksum mismatch for table {name}; the archive is corrupt or was modified"
                )
            rows[name] = decoded
    return LoadedBackup(manifest, rows)


def verify_backup_key(backup: LoadedBackup, master: MasterKey) -> int:
    """Check the master key against the backup's canary and every credential; returns credentials checked."""
    states = backup.rows.get("master_key_state", [])
    if states:
        state = states[0]
        if state["kek_id"] != master.kek_id or not verify_canary(
            master, state["canary_ciphertext"], state["canary_nonce"]
        ):
            raise BackupError(
                f"the configured master key (id {master.kek_id}) does not match the backup "
                f"(id {state['kek_id']})"
            )
    checked = 0
    for row in backup.rows.get("credentials", []):
        enc = EncryptedSecret(
            row["secret_ciphertext"], row["secret_nonce"], row["wrapped_dek"], row["dek_nonce"], row["kek_id"]
        )
        try:
            decrypt_secret(
                master,
                enc,
                credential_id=row["id"],
                provider_slug=row["provider_slug"],
                version=row["secret_version"],
            )
        except SecretDecryptError as exc:
            raise BackupError(
                f"credential {row['id']} in the backup cannot be decrypted with this master key"
            ) from exc
        checked += 1
    return checked


def _existing_row_count(sync_conn: Connection) -> int:
    inspector = inspect(sync_conn)
    total = 0
    for name in inspector.get_table_names():
        if name in _SKIP_TABLES:
            continue
        table = Table(name, MetaData(), autoload_with=sync_conn)
        total += int(sync_conn.execute(select(func.count()).select_from(table)).scalar_one())
    return total


def _drop_everything(sync_conn: Connection) -> None:
    metadata = MetaData()
    metadata.reflect(bind=sync_conn)
    metadata.drop_all(bind=sync_conn)


def _chunks(items: list[dict[str, Any]], size: int = 500) -> Iterator[list[dict[str, Any]]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _neutralise_access_rows(backup: LoadedBackup, now: datetime) -> dict[str, list[dict[str, Any]]]:
    """Restored sessions are revoked and unused setup tokens invalidated: a backup never carries live
    access into the restored installation."""
    rows = dict(backup.rows)
    rows["sessions"] = [
        {**r, "revoked_at": r.get("revoked_at") or now} for r in backup.rows.get("sessions", [])
    ]
    rows["setup_tokens"] = [
        {**r, "invalidated_at": r.get("invalidated_at") or (None if r.get("used_at") else now)}
        for r in backup.rows.get("setup_tokens", [])
    ]
    return rows


def _restore_sync(
    sync_conn: Connection, manifest: dict[str, Any], rows: dict[str, list[dict[str, Any]]], force: bool
) -> dict[str, int]:
    existing = _existing_row_count(sync_conn)
    if existing and not force:
        raise BackupError(
            f"target database is not empty ({existing} rows); restore needs an empty database or --force"
        )
    previous_version = _config_version_of(sync_conn)
    _drop_everything(sync_conn)
    migrate.upgrade_on_connection(sync_conn, manifest["schema_revision"])
    counts: dict[str, int] = {}
    for name in manifest["table_order"]:
        kinds: dict[str, ColumnKind] = manifest["tables"][name]["columns"]
        columns = [
            Column(col, type_) if (type_ := _type_for(kind)) is not None else Column(col)
            for col, kind in kinds.items()
        ]
        table = Table(name, MetaData(), *columns)
        table_rows = rows.get(name, [])
        for chunk in _chunks(table_rows):
            sync_conn.execute(insert(table), chunk)
        counts[name] = len(table_rows)
    migrate.upgrade_on_connection(sync_conn, "head")
    # Every process caching routing config must rebuild: the new version is strictly greater than both the
    # pre-restore version and whatever the migration seeded.
    current = _config_version_of(sync_conn)
    sync_conn.execute(
        text("UPDATE config_state SET version = :v WHERE id = 1"), {"v": max(previous_version, current) + 1}
    )
    return counts


def _config_version_of(sync_conn: Connection) -> int:
    if "config_state" not in inspect(sync_conn).get_table_names():
        return 0
    value = sync_conn.execute(text("SELECT version FROM config_state WHERE id = 1")).scalar_one_or_none()
    return int(value) if value is not None else 0


async def _has_data(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        return bool(await conn.run_sync(_existing_row_count))


async def restore_backup(
    engine: AsyncEngine,
    backup: LoadedBackup,
    master: MasterKey,
    *,
    clock: Clock,
    force: bool = False,
    pre_restore_dir: Path | None = None,
) -> dict[str, int]:
    """Restore an authenticated ``backup`` into the database behind ``engine`` atomically.

    The server must not be running. With ``force`` and ``pre_restore_dir``, a non-empty target is first
    backed up to ``pre_restore_dir/pre-restore-<timestamp>.zip``."""
    if not manifest_authentic(backup.manifest, master):
        raise BackupError("backup manifest is not authenticated by this master key")
    verify_backup_key(backup, master)
    owners = backup.rows.get("owners", [])
    if len(owners) > 1:
        raise BackupError(f"backup contains {len(owners)} owner accounts; Keyladder has exactly one owner")
    if force and pre_restore_dir is not None and await _has_data(engine):
        stamp = clock.now().strftime("%Y%m%dT%H%M%S%fZ")
        await create_backup(
            engine,
            create_sessionmaker(engine),
            pre_restore_dir / f"pre-restore-{stamp}.zip",
            clock=clock,
            master=master,
        )
    rows = _neutralise_access_rows(backup, clock.now())
    async with engine.connect() as conn:
        conn = await conn.execution_options(**{WRITE_LOCK_OPTION: True})
        async with conn.begin():
            return await conn.run_sync(_restore_sync, backup.manifest, rows, force)
