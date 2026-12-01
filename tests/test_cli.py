"""``keyladder`` CLI: migrate, reset-owner, apply/export, backup/restore, rotate-master-key."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from keyladder.cli import app
from keyladder.security.crypto import MasterKey

runner = CliRunner()
SECRET = "sk-proj-CLISECRET-abcdefghijklmnop0123"

CONFIG = """
version: 1
settings:
  trace_retention_days: 7
projects:
  - slug: web
    name: Web app
pools:
  - name: openai-org
    provider: openai
models:
  - provider: openai
    model_id: gpt-cli
    context_window: 128000
credentials:
  - provider: openai
    name: primary
    secret: ${KEYLADDER_SECRET_OPENAI_PRIMARY}
    priority: 10
    pool: openai-org
    allowed_projects: [web]
    models:
      - model: gpt-cli
routes:
  - name: coder
    config: {strategy: priority}
limits:
  - name: web-daily
    scope_type: project
    scope: web
    metric: requests
    window_kind: day
    timezone: America/New_York
    cap: 1000
    reserve: 100
  - name: primary-rpm
    scope_type: credential
    scope: openai/primary
    metric: requests
    window_kind: rolling
    window_seconds: 60
    cap: 60
"""


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> Path:
    monkeypatch.setenv("KEYLADDER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("KEYLADDER_SECRET_OPENAI_PRIMARY", SECRET)
    return data_dir


def invoke(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_version_and_migrate(env: Path) -> None:
    assert "keyladder" in invoke("version")
    assert "database at revision" in invoke("migrate")
    assert (env / "keyladder.db").exists()


def test_reset_owner_prints_one_time_link(env: Path) -> None:
    output = invoke("reset-owner")
    assert "http://127.0.0.1:8787/setup?token=kls_" in output and "create" in output


def test_apply_is_idempotent_and_export_has_no_secrets(env: Path, tmp_path: Path) -> None:
    config = tmp_path / "keyladder.yaml"
    config.write_text(CONFIG)
    dry = invoke("apply", str(config), "--dry-run")
    assert "dry run" in dry and "create credential openai/primary" in dry.replace("   ", " ").replace(
        "  ", " "
    )
    first = invoke("apply", str(config))
    assert "0 change(s)" not in first and SECRET not in first
    second = invoke("apply", str(config))
    assert second.strip().endswith("unchanged") and "0 change(s)" in second
    exported = invoke("export")
    assert SECRET not in exported and "openai/primary" in exported and "scope: web" in exported
    # Round trip: applying the export changes nothing.
    exported_file = tmp_path / "export.yaml"
    invoke("export", "--output", str(exported_file))
    assert SECRET not in exported_file.read_text()
    assert "0 change(s)" in invoke("apply", str(exported_file))
    # Prune removes what the file no longer names.
    config.write_text(CONFIG.split("limits:")[0])
    pruned = invoke("apply", str(config), "--prune")
    assert "delete limit web-daily" in pruned.replace("   ", " ").replace("  ", " ")


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        (
            "credentials:\n- {provider: openai, name: x, secret: sk-literal-secret-123456}\n",
            "environment references",
        ),
        (
            "credentials:\n- {provider: openai, name: x, secret: '${KEYLADDER_SECRET_MISSING}'}\n",
            "KEYLADDER_SECRET_MISSING is not set",
        ),
        (
            "credentials:\n- {provider: openai, name: x, secret: '${AWS_SECRET_ACCESS_KEY}'}\n",
            "is not allowed",
        ),
        (
            "credentials:\n- {provider: openai, name: x, secret: '${KEYLADDER_MASTER_KEY}'}\n",
            "Keyladder setting",
        ),
        ("credentials:\n- {provider: openai, name: x}\n", "secret reference is required"),
        (
            "limits:\n- {name: l, scope_type: gateway, metric: requests, window_kind: day,"
            " cap: 5, reserve: 9}\n",
            "reserve",
        ),
        ("projects: [", "invalid YAML"),
        ("unknown_section: 1\n", "unknown_section"),
    ],
)
def test_apply_rejects_bad_documents(env: Path, tmp_path: Path, doc: str, message: str) -> None:
    config = tmp_path / "bad.yaml"
    config.write_text(doc)
    result = runner.invoke(app, ["apply", str(config)])
    assert result.exit_code != 0
    assert message in result.output
    assert "sk-literal-secret-123456" not in result.output


def test_backup_restore_and_rotation(env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "keyladder.yaml"
    config.write_text(CONFIG)
    invoke("apply", str(config))
    archive = tmp_path / "backup.zip"
    assert "backup written" in invoke("backup", "--output", str(archive))

    # Restore into a fresh data dir that has the same master key.
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy2(env / "master.key", other / "master.key")
    monkeypatch.setenv("KEYLADDER_DATA_DIR", str(other))
    assert "restored" in invoke("restore", str(archive))
    assert "openai/primary" in invoke("export")
    refused = runner.invoke(app, ["restore", str(archive)])
    assert refused.exit_code != 0 and "not empty" in refused.output
    assert "restored" in invoke("restore", str(archive), "--force")

    # A different master key is refused before anything is written.
    third = tmp_path / "third"
    third.mkdir()
    monkeypatch.setenv("KEYLADDER_DATA_DIR", str(third))
    monkeypatch.setenv("KEYLADDER_MASTER_KEY", MasterKey.generate().to_b64())
    wrong = runner.invoke(app, ["restore", str(archive)])
    assert wrong.exit_code != 0 and "does not match" in wrong.output
    monkeypatch.delenv("KEYLADDER_MASTER_KEY")

    # Rotation on the restored copy keeps credentials decryptable.
    monkeypatch.setenv("KEYLADDER_DATA_DIR", str(other))
    old_key = (other / "master.key").read_text()
    rotated = invoke("rotate-master-key")
    assert "rotated 1 credential(s)" in rotated
    assert (other / "master.key").read_text() != old_key
    assert "openai/primary" in invoke("export")  # runtime opens with the new key


def test_backup_keep_prunes_only_old_automatic_backups(env: Path) -> None:
    invoke("migrate")
    backups = env / "backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    old = [backups / f"keyladder-backup-2025010{i}T000000Z.klbak" for i in range(1, 4)]
    safety = backups / "pre-rotation-20250101T000000000000Z.klbak"
    for path in [*old, safety]:
        path.write_bytes(b"old")
    out = invoke("backup", "--keep", "2")
    written = [p for p in backups.glob("keyladder-backup-*.klbak") if p not in old]
    assert len(written) == 1 and written[0].read_bytes().startswith(b"KEYLADDER-BACKUP")
    assert sorted(backups.iterdir()) == sorted([old[2], written[0], safety])
    assert out.count("removed old backup") == 2
    refused = runner.invoke(app, ["backup", "--keep", "0"])
    assert refused.exit_code != 0


def test_restore_of_unencrypted_v2_backup_warns(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import json
    import zipfile

    from keyladder.security.master_key import read_key_file
    from keyladder.services.backup import decrypt_archive, seal_manifest

    invoke("migrate")
    archive = tmp_path / "b.klbak"
    invoke("backup", "--output", str(archive))
    key = read_key_file(env / "master.key")
    legacy = tmp_path / "legacy.zip"
    with (
        zipfile.ZipFile(io.BytesIO(decrypt_archive(archive, key))) as src,
        zipfile.ZipFile(legacy, "w") as dst,
    ):
        for name in src.namelist():
            content = src.read(name)
            if name == "manifest.json":
                manifest = {**json.loads(content), "format_version": 2}
                content = json.dumps(seal_manifest(manifest, key)).encode()
            dst.writestr(name, content)
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy2(env / "master.key", other / "master.key")
    monkeypatch.setenv("KEYLADDER_DATA_DIR", str(other))
    result = runner.invoke(app, ["restore", str(legacy)])
    assert result.exit_code == 0, result.output
    assert "unencrypted format v2" in result.output and "restored" in result.output


def test_restore_without_key_fails(env: Path, tmp_path: Path) -> None:
    archive = tmp_path / "x.zip"
    archive.write_bytes(b"not a zip")
    result = runner.invoke(app, ["restore", str(archive)])
    assert result.exit_code != 0 and "no master key" in result.output


def test_serve_refuses_remote_bind(env: Path) -> None:
    result = runner.invoke(app, ["serve", "--host", "0.0.0.0"])  # noqa: S104
    assert result.exit_code == 2 and "non-loopback" in result.output


def test_mock_upstream_loopback_only(env: Path) -> None:
    result = runner.invoke(app, ["mock-upstream", "--host", "0.0.0.0"])  # noqa: S104
    assert result.exit_code == 2
