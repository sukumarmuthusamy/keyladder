"""Operations steps for evaluation scenarios (category ``operations``).

A request may name an ``operation`` that runs before it is sent. Each operation works on the scenario's
own throwaway gateway, uses the same code paths an operator uses (``create_backup``/``read_backup``/
``restore_backup``, the startup master-key check, ``migrate.upgrade``), records its own checks, and leaves
a running gateway behind so the request that follows proves the installation still serves traffic:

``backup_restore``
    Back up the live database (encrypted archive), stop the gateway, restore the archive into a **blank**
    database (a new data directory with only the master key), and start the gateway on it.
``restart_without_master_key``
    Stop the gateway and start it with no master key configured: startup must refuse
    (``master_key_missing``) without changing a byte of the database. Then start it with the key again.
``failed_migration``
    Stop the gateway and run the migration step with an extra, deliberately failing revision that first
    creates a table and deletes every virtual key: the upgrade must fail, and the transaction must leave
    the schema revision, the tables and the data exactly as they were. Then start the gateway again.
"""

from __future__ import annotations

import hashlib
import json
import textwrap
from collections.abc import Awaitable, Callable

from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncEngine

from keyladder.db import migrate
from keyladder.db.engine import create_engine
from keyladder.db.models import VirtualKey
from keyladder.evals.checks import Checker
from keyladder.evals.gateway import EvalGateway, database_files, eval_settings
from keyladder.evals.schema import OperationSpec
from keyladder.security.crypto import MasterKey, MasterKeyError
from keyladder.services.backup import create_backup, is_encrypted_archive, read_backup, restore_backup

FAILING_REVISION = "eval_failing"
PARTIAL_TABLE = "eval_partial_migration"


async def run_operation(chk: Checker, gw: EvalGateway, op: OperationSpec, request_id: str) -> None:
    runners: dict[str, Callable[[Checker, EvalGateway, str], Awaitable[None]]] = {
        "backup_restore": _backup_restore,
        "restart_without_master_key": _restart_without_master_key,
        "failed_migration": _failed_migration,
    }
    await runners[op.kind](chk, gw, f"operation.{request_id}")


def _master_b64(gw: EvalGateway) -> str:
    assert gw.settings.master_key is not None, "evaluation gateways always run with an explicit key"
    return gw.settings.master_key.get_secret_value()


def _db_digest(gw: EvalGateway) -> str:
    digest = hashlib.sha256()
    for path in database_files(gw):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


# --------------------------------------------------------------------------- backup and restore


async def _backup_restore(chk: Checker, gw: EvalGateway, cid: str) -> None:
    assert gw.root is not None
    master_b64 = _master_b64(gw)
    master = MasterKey.from_b64(master_b64)
    archive = gw.root / "backups" / "keyladder-backup-eval.klbak"
    ctx = gw.app.state.ctx
    info = await create_backup(ctx.engine, ctx.sessionmaker, archive, clock=gw.clock, master=master)
    raw = archive.read_bytes()
    leaked = sorted(label for label, value in _probes(gw).items() if value.encode() in raw)
    chk.check(
        f"{cid}.backup_encrypted",
        is_encrypted_archive(archive) and not leaked and b"manifest.json" not in raw,
        "an encrypted archive with no plaintext secret, key or table data",
        leaked or "encrypted",
        "the backup file is encrypted and leaks nothing"
        if not leaked
        else f"the backup file contains {leaked}",
        "leaks",
    )
    await gw.stop()
    target_dir = gw.root / "restored"
    target_dir.mkdir(mode=0o700)
    settings = eval_settings(target_dir, master_b64)
    engine = create_engine(settings.resolved_database_url)
    try:
        loaded = read_backup(archive, master)
        counts = await restore_backup(engine, loaded, master, clock=gw.clock)
    finally:
        await engine.dispose()
    chk.equal(
        f"{cid}.restored_rows",
        dict(sorted(info.row_counts.items())),
        dict(sorted(counts.items())),
        "rows restored into a blank database",
        None,
    )
    gw.data_dir = target_dir
    gw.admin_headers = None  # restore revokes every session: the next admin read signs in again
    await gw.start(settings)


def _probes(gw: EvalGateway) -> dict[str, str]:
    probes = {f"credential secret ({n})": v for n, v in gw.secrets.items()}
    probes.update({f"virtual key ({n})": v for n, v in gw.keys.items()})
    probes["master key"] = _master_b64(gw)
    return probes


# --------------------------------------------------------------------------- missing master key


async def _restart_without_master_key(chk: Checker, gw: EvalGateway, cid: str) -> None:
    master_b64 = _master_b64(gw)
    keyed = gw.settings
    await gw.stop()
    before = _db_digest(gw)
    code: str | None = None
    try:
        await gw.start(eval_settings(gw.data_dir, None))
    except MasterKeyError as exc:
        code = exc.code
    else:  # pragma: no cover - only when the fail-closed check regresses
        await gw.stop()
    chk.equal(f"{cid}.startup_refused", "master_key_missing", code, "startup error without the key", None)
    chk.check(
        f"{cid}.data_untouched",
        _db_digest(gw) == before and not (gw.data_dir / "master.key").exists(),
        "database files unchanged and no new key generated",
        "unchanged" if _db_digest(gw) == before else "changed",
        "the refused start changed nothing" if _db_digest(gw) == before else "the refused start wrote data",
        None,
    )
    assert keyed.master_key is not None and keyed.master_key.get_secret_value() == master_b64
    await gw.start(keyed)


# --------------------------------------------------------------------------- failed migration


_FAILING_MIGRATION = '''
"""Evaluation-only revision: changes schema and data, then fails (operations.failed-migration)."""

import sqlalchemy as sa
from alembic import op

revision = "{revision}"
down_revision = "{down}"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("{table}", sa.Column("id", sa.Integer(), primary_key=True))
    op.execute("INSERT INTO {table} (id) VALUES (1)")
    op.execute("DELETE FROM virtual_keys")
    raise RuntimeError("simulated failure in the middle of migration {revision}")


def downgrade() -> None:
    op.drop_table("{table}")
'''


async def _failed_migration(chk: Checker, gw: EvalGateway, cid: str) -> None:
    assert gw.root is not None
    await gw.stop()
    head = migrate.head_revision()
    location = gw.root / "failing-migration"
    location.mkdir(mode=0o700, exist_ok=True)
    (location / f"{FAILING_REVISION}.py").write_text(
        textwrap.dedent(_FAILING_MIGRATION).format(revision=FAILING_REVISION, down=head, table=PARTIAL_TABLE),
        encoding="utf-8",
    )
    engine = create_engine(gw.settings.resolved_database_url)
    error: str | None = None
    try:
        keys_before = await _count_keys(engine)
        try:
            await migrate.upgrade(engine, FAILING_REVISION, extra_version_locations=[location])
        except RuntimeError as exc:
            error = str(exc)
        revision = await migrate.current_revision(engine)
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        keys_after = await _count_keys(engine)
    finally:
        await engine.dispose()
    chk.check(
        f"{cid}.upgrade_failed",
        error is not None and "simulated failure" in error,
        "the upgrade raises",
        error or "no error",
        "the failing revision aborted the upgrade" if error else "the failing revision did not fail",
        None,
    )
    chk.equal(f"{cid}.revision_unchanged", head, revision, "schema revision after the failure", None)
    observed = {"partial_table": PARTIAL_TABLE in tables, "virtual_keys": keys_after}
    chk.equal(
        f"{cid}.rolled_back",
        {"partial_table": False, "virtual_keys": keys_before},
        observed,
        "schema and data after the failed upgrade (" + json.dumps(observed) + ")",
        None,
    )
    await gw.start()


async def _count_keys(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(select(func.count()).select_from(VirtualKey))).scalar_one())
