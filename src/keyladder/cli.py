"""``keyladder`` command line interface."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from keyladder import __version__
from keyladder.clock import SystemClock
from keyladder.db import migrate as db_migrate
from keyladder.db.engine import create_engine
from keyladder.db.tx import write_tx
from keyladder.errors import GatewayError
from keyladder.observability.logging import configure_logging
from keyladder.runtime import runtime_scope
from keyladder.security.crypto import CryptoError, MasterKey
from keyladder.security.local_peers import LocalPeersError, resolve_local_peers
from keyladder.security.master_key import configured_master_key, read_key_file
from keyladder.security.server_lock import server_running
from keyladder.services import owner as owner_svc
from keyladder.services.audit import CLI
from keyladder.services.backup import (
    LEGACY_WARNING,
    BackupError,
    create_backup,
    default_backup_name,
    prune_backups,
    read_backup,
    restore_backup,
)
from keyladder.services.catalog_sync import sync_catalog
from keyladder.services.config_io import (
    ApplyResult,
    apply_document,
    export_document,
    parse_document,
    render_yaml,
)
from keyladder.services.key_rotation import RotationError, rotate_master_key
from keyladder.settings import Settings, is_loopback_host

app = typer.Typer(
    name="keyladder", help="Local-first LLM gateway.", no_args_is_help=True, add_completion=False
)


def _fail(message: str, code: int = 1) -> typer.Exit:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _settings(**overrides: Any) -> Settings:
    try:
        settings = Settings(**{k: v for k, v in overrides.items() if v is not None})
    except ValidationError as exc:
        first = exc.errors()[0]
        raise _fail(f"invalid configuration: {first['msg']}", 2) from None
    configure_logging(settings.log_level)
    return settings


def _run[T](coro_fn: Callable[[], Awaitable[T]]) -> T:
    async def wrapper() -> T:
        return await coro_fn()

    try:
        return asyncio.run(wrapper())
    except (CryptoError, BackupError, RotationError) as exc:
        raise _fail(str(exc)) from None
    except SQLAlchemyError as exc:
        # One line, no SQL or parameters (they could contain data from the database).
        raise _fail(f"database error: {type(exc).__name__}; nothing was committed") from None
    except GatewayError as exc:
        raise _fail(exc.message) from None


@app.command()
def serve(
    host: Annotated[str | None, typer.Option(help="bind address (default KEYLADDER_HOST)")] = None,
    port: Annotated[int | None, typer.Option(help="port (default KEYLADDER_PORT)")] = None,
    demo: Annotated[
        bool, typer.Option("--demo", help="seed DEMO mock providers/credentials (no API key needed)")
    ] = False,
) -> None:
    """Run the gateway server."""
    settings = _settings(host=host, port=port)
    if not is_loopback_host(settings.host) and not settings.allow_remote:  # pragma: no cover - settings guard
        raise _fail("refusing to bind to a non-loopback address without KEYLADDER_ALLOW_REMOTE=true", 2)
    if settings.allow_remote and not is_loopback_host(settings.host):
        typer.secho(
            "warning: remote access enabled; put TLS in front of Keyladder and set KEYLADDER_ALLOWED_HOSTS",
            fg=typer.colors.YELLOW,
            err=True,
        )
        if settings.insecure_http:
            typer.secho(
                "WARNING: KEYLADDER_INSECURE_HTTP=true: remote sign-in over plain http is accepted and "
                "session cookies are not marked Secure. Passwords, setup tokens and sessions cross the "
                "network in clear text.",
                fg=typer.colors.RED,
                err=True,
            )
        elif not settings.trusted_proxies and not (settings.local_peers or settings.container_local):
            typer.secho(
                "note: remote clients must reach Keyladder over TLS; plain-http setup/login from remote "
                "addresses is refused (set KEYLADDER_TRUSTED_PROXIES to your TLS proxy's address)",
                fg=typer.colors.YELLOW,
                err=True,
            )
    try:
        resolve_local_peers(settings.local_peers, settings.container_local)
    except LocalPeersError as exc:
        raise _fail(str(exc), 2) from None
    import uvicorn

    from keyladder.app import create_app

    uvicorn.run(
        create_app(settings, demo=True if demo else None),
        host=settings.host,
        port=settings.port,
        access_log=False,
        log_config=None,
        proxy_headers=bool(settings.trusted_proxies),
        forwarded_allow_ips=",".join(settings.trusted_proxies) or None,
        server_header=False,
    )


@app.command()
def migrate() -> None:
    """Upgrade the database schema to the latest revision."""
    settings = _settings()

    async def go() -> str | None:
        engine = create_engine(settings.resolved_database_url)
        try:
            await db_migrate.upgrade(engine)
            return await db_migrate.current_revision(engine)
        finally:
            await engine.dispose()

    typer.echo(f"database at revision {_run(go)}")


@app.command("reset-owner")
def reset_owner() -> None:
    """Issue a one-time setup token that creates or resets the owner account (local access required)."""
    settings = _settings()

    async def go() -> tuple[str, str]:
        async with runtime_scope(settings) as rt, rt.sessionmaker() as db, write_tx(db):
            purpose = "reset" if await owner_svc.owner_exists(db) else "initial"
            token = await owner_svc.issue_setup_token(
                db, purpose=purpose, clock=rt.clock, ttl=timedelta(minutes=settings.setup_token_ttl_minutes)
            )
            return token, purpose

    token, purpose = _run(go)
    typer.echo(f"Open this one-time link to {'reset' if purpose == 'reset' else 'create'} the owner account:")
    typer.echo(f"  {owner_svc.setup_url(settings.host, settings.port, token)}")
    typer.echo("Existing sessions are revoked when the reset completes.")


@app.command()
def apply(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
    prune: Annotated[
        bool, typer.Option(help="delete projects/pools/credentials/routes/limits not in FILE")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="show the plan without changing anything")
    ] = False,
    allow_env: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-env",
            help="allow this environment variable as a secret reference (repeatable); "
            "KEYLADDER_SECRET_* variables are always allowed",
        ),
    ] = None,
    confirm_paid_usage: Annotated[
        bool, typer.Option("--confirm-paid-usage", help="required when FILE turns paid usage on")
    ] = False,
) -> None:
    """Apply a YAML configuration (upsert by name; secrets only as ${KEYLADDER_SECRET_*} references)."""
    settings = _settings()
    try:
        doc = parse_document(file.read_text(encoding="utf-8"))
    except GatewayError as exc:
        raise _fail(exc.message) from None

    class _Rollback(Exception):
        pass

    async def go() -> ApplyResult:
        async with runtime_scope(settings) as rt, rt.sessionmaker() as db:
            try:
                async with write_tx(db):
                    # The server syncs the bundled catalog at startup; do the same here, so a document can
                    # name catalog models even before the server has run once (rolled back on --dry-run).
                    await sync_catalog(db, clock=rt.clock)
                    result = await apply_document(
                        db,
                        doc,
                        master=rt.master_key,
                        clock=rt.clock,
                        actor=CLI,
                        prune=prune,
                        allowed_env=frozenset(allow_env or ()),
                        confirm_paid_usage=confirm_paid_usage,
                    )
                    if dry_run:
                        raise _Rollback
            except _Rollback:
                pass
            return result

    outcome = _run(go)
    changes = outcome.changes
    for change in changes:
        if change.action != "unchanged":
            extra = f" ({', '.join(change.fields)})" if change.fields else ""
            typer.echo(f"{change.action:>9} {change.kind} {change.name}{extra}")
            if change.effective_base_url:
                typer.echo(f"          requests will go to {change.effective_base_url}")
    for credential, variable in outcome.secret_refs:
        typer.echo(f"   secret {credential} <- ${{{variable}}}")
    for warning in outcome.warnings:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
    changed = sum(1 for c in changes if c.action != "unchanged")
    suffix = " (dry run, nothing written)" if dry_run else ""
    typer.echo(f"{changed} change(s), {len(changes) - changed} unchanged{suffix}")


@app.command()
def export(output: Annotated[Path | None, typer.Option("--output", "-o")] = None) -> None:
    """Export non-secret configuration as YAML."""
    settings = _settings()

    async def go() -> str:
        async with runtime_scope(settings) as rt, rt.sessionmaker() as db:
            return render_yaml(await export_document(db))

    text = _run(go)
    if output is None:
        sys.stdout.write(text)
    else:
        output.write_text(text, encoding="utf-8")
        typer.echo(f"wrote {output}")


@app.command()
def backup(
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    keep: Annotated[
        int | None,
        typer.Option(
            "--keep",
            min=1,
            help="after writing, keep only the newest N automatically named backups "
            "(keyladder-backup-<timestamp>.klbak) in the backup's directory; pre-rotation and "
            "pre-restore copies are never deleted",
        ),
    ] = None,
) -> None:
    """Write a consistent, encrypted backup archive (the master key is NOT included)."""
    settings = _settings()

    async def go() -> Path:
        async with runtime_scope(settings) as rt:
            stamp = rt.clock.now().strftime("%Y%m%dT%H%M%SZ")
            target = output or settings.backups_dir / default_backup_name(stamp)
            info = await create_backup(
                rt.engine, rt.sessionmaker, target, clock=rt.clock, master=rt.master_key
            )
            return info.path

    path = _run(go)
    typer.echo(f"backup written to {path}")
    if keep is not None:
        try:
            removed = prune_backups(path.parent, keep)
        except (BackupError, OSError) as exc:
            raise _fail(f"backup written, but pruning old backups failed: {exc}") from None
        for old in removed:
            typer.echo(f"removed old backup {old}")
    typer.echo("Keep the master key backed up separately; it is required to restore.")


@app.command()
def restore(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
    force: Annotated[bool, typer.Option(help="wipe a non-empty target database first")] = False,
) -> None:
    """Restore a backup into the configured database (stop the server first)."""
    settings = _settings()
    loaded = configured_master_key(settings)
    if loaded is None:
        raise _fail("no master key configured; set KEYLADDER_MASTER_KEY or restore the master key file first")
    try:
        data = read_backup(file, loaded.key)
    except BackupError as exc:
        raise _fail(str(exc)) from None
    if not data.encrypted:
        typer.secho(f"warning: {LEGACY_WARNING}", fg=typer.colors.YELLOW, err=True)

    async def go() -> dict[str, int]:
        engine = create_engine(settings.resolved_database_url)
        try:
            return await restore_backup(
                engine,
                data,
                loaded.key,
                clock=SystemClock(),
                force=force,
                pre_restore_dir=settings.backups_dir,
            )
        finally:
            await engine.dispose()

    counts = _run(go)
    typer.echo(f"restored {sum(counts.values())} rows into {len(counts)} tables")
    typer.echo("All restored sessions were revoked; sign in again.")


@app.command("rotate-master-key")
def rotate_master_key_cmd(
    new_key_file: Annotated[
        Path | None, typer.Option(help="file holding the new key (default: generate one)")
    ] = None,
    output: Annotated[
        Path | None, typer.Option(help="where to write the new key when the key comes from env")
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="rotate even though a running server was detected")
    ] = False,
) -> None:
    """Re-wrap every credential data key under a new master key (stop the server first)."""
    settings = _settings()
    if server_running(settings.data_dir) and not force:
        raise _fail(
            "a Keyladder server is running on this data directory. Stop it first: a running server keeps "
            "the old key in memory and refuses traffic and credential writes until it is restarted. "
            "(--force skips this check.)",
            2,
        )
    new_key = read_key_file(new_key_file) if new_key_file else MasterKey.generate()

    async def go() -> Any:
        async with runtime_scope(settings) as rt:
            return await rotate_master_key(
                rt.engine,
                rt.sessionmaker,
                rt.loaded_key,
                new_key,
                key_file=settings.resolved_master_key_file,
                backups_dir=settings.backups_dir,
                clock=rt.clock,
                output_path=output,
            )

    report = _run(go)
    typer.echo(
        f"rotated {report.credentials} credential(s): key id {report.old_kek_id} -> {report.new_kek_id}"
    )
    typer.echo(f"pre-rotation backup: {report.backup_path}")
    if report.key_backup_path:
        typer.echo(
            f"previous key kept at {report.key_backup_path} (delete it once you have verified the new key)"
        )
    if settings.master_key is not None:
        typer.echo(f"new key written to {report.key_path}; set KEYLADDER_MASTER_KEY to it before restarting")


@app.command("demo")
def demo_cmd(
    remove: Annotated[
        bool, typer.Option("--remove", help="delete every DEMO object (history is kept)")
    ] = False,
) -> None:
    """Manage demo data (``keyladder serve --demo`` seeds it)."""
    if not remove:
        typer.echo(
            "Start the demo with `keyladder serve --demo`; remove its data with `keyladder demo --remove`."
        )
        return
    settings = _settings()

    async def go() -> dict[str, int]:
        from keyladder.services.demo import remove_demo

        async with runtime_scope(settings) as rt, rt.sessionmaker() as db, write_tx(db):
            return await remove_demo(db, clock=rt.clock, actor=CLI)

    counts = _run(go)
    typer.echo("removed demo data: " + ", ".join(f"{k}={v}" for k, v in counts.items()))


@app.command("live-check")
def live_check_cmd(
    credential: Annotated[list[str] | None, typer.Option(help="provider/name (repeatable)")] = None,
    provider: Annotated[list[str] | None, typer.Option(help="only this provider (repeatable)")] = None,
    model: Annotated[list[str] | None, typer.Option(help="probe only provider/model_id (repeatable)")] = None,
    probe: Annotated[bool, typer.Option("--probe", help="send tiny inference probes (opt-in)")] = False,
    include_vision: Annotated[bool, typer.Option("--include-vision")] = False,
    reprobe: Annotated[
        bool, typer.Option("--reprobe", help="also re-probe already verified capabilities")
    ] = False,
    max_calls: Annotated[int, typer.Option(help="total probe calls (max 100)")] = 20,
    per_provider: Annotated[int, typer.Option(help="probe calls per provider")] = 6,
    delay: Annotated[float, typer.Option(help="seconds between calls to one provider")] = 2.0,
    allow_paid: Annotated[bool, typer.Option("--allow-paid")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="print the probe plan only")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="run the probe plan without asking")] = False,
    no_write: Annotated[bool, typer.Option("--no-write", help="record nothing")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check real credentials (free: no inference) and, with --probe, verify capabilities with tiny calls."""
    from keyladder.services import live_check as lc

    settings = _settings()
    options = lc.LiveCheckOptions(
        credentials=tuple(credential or ()),
        providers=tuple(provider or ()),
        models=tuple(model or ()),
        probe=probe,
        include_vision=include_vision,
        reprobe=reprobe,
        max_calls=max_calls,
        per_provider=per_provider,
        min_delay_s=delay,
        allow_paid=allow_paid,
        dry_run=dry_run,
        write=not no_write,
    )
    try:
        options.validate()
    except lc.LiveCheckError as exc:
        raise _fail(str(exc), 2) from None

    async def confirm(report: lc.LiveCheckReport) -> bool:
        if not as_json:
            for line in lc.render_plan(report):
                typer.echo(line)
        for warning in report.warnings:
            typer.secho(f"WARNING: {warning}", fg=typer.colors.RED, err=True)
        if yes:
            return True
        if as_json or not sys.stdin.isatty():
            typer.secho("not confirmed: pass --yes to run the probe plan", err=True)
            return False
        return typer.confirm(f"Send {len(report.plan)} probe call(s)?", default=False)

    report = _run(lambda: lc.run_cli(settings, options, confirm=confirm))
    if as_json:
        sys.stdout.write(json.dumps(report.to_json(), indent=2, default=str) + "\n")
        return
    if dry_run and report.plan:
        for line in lc.render_plan(report):
            typer.echo(line)
        typer.echo("dry run: nothing was sent")
    for line in lc.render_summary(report):
        typer.echo(line)


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(f"keyladder {__version__}")


@app.command("mock-upstream")
def mock_upstream(
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8788,
) -> None:
    """Run the scripted fake provider used by tests and evals."""
    if not is_loopback_host(host):
        raise _fail("the mock upstream only binds to loopback addresses", 2)
    try:
        server = importlib.import_module("keyladder.mock_upstream.server")
    except ImportError:
        raise _fail("keyladder.mock_upstream.server is not available in this build") from None
    server.run(host, port)


from keyladder.evals.cli import bench_cmd, eval_app  # noqa: E402 - evaluation lab (heavy imports are lazy)

app.add_typer(eval_app, name="eval")
app.command("bench")(bench_cmd)


def main() -> None:
    app()
