"""Master key lifecycle (fail closed), rotation, backup/restore and env credential import."""

from __future__ import annotations

import io
import json
import logging
import os
import stat
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import func, select

from keyladder.clock import FakeClock
from keyladder.db.engine import create_engine, create_sessionmaker
from keyladder.db.models import AuditEvent, Credential, MasterKeyState
from keyladder.runtime import open_runtime
from keyladder.security.crypto import MasterKey, MasterKeyError
from keyladder.security.master_key import PENDING_SUFFIX, write_key_file
from keyladder.services import credentials as creds
from keyladder.services.backup import (
    ENVELOPE_MAGIC,
    BackupError,
    create_backup,
    decrypt_archive,
    encrypt_archive,
    is_encrypted_archive,
    prune_backups,
    read_backup,
    restore_backup,
    seal_manifest,
)
from keyladder.services.env_import import import_env_credentials
from keyladder.services.key_rotation import RotationError, rewrap_all, rotate_master_key
from tests.conftest import make_settings
from tests.helpers import add_credential

# Windows has no POSIX permission bits (docs/security/threat-model.md); the 0600 checks are POSIX-only.
POSIX_MODES = os.name == "posix"

SECRET = "sk-proj-SECRETVALUE-0123456789abcdef"


async def _secrets(maker, master: MasterKey) -> dict[str, str]:  # type: ignore[no-untyped-def]
    async with maker() as db:
        rows = (await db.execute(select(Credential))).scalars().all()
        return {r.name: creds.decrypt_credential_secret(master, r) for r in rows}


def _header(raw: bytes) -> bytes:
    start = len(ENVELOPE_MAGIC) + 4
    return raw[start : start + int.from_bytes(raw[len(ENVELOPE_MAGIC) : start])]


def _as_v2_zip(zip_bytes: bytes, master: MasterKey) -> bytes:
    """What ``keyladder backup`` wrote before the envelope existed: the same zip, manifest version 2."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as src, zipfile.ZipFile(out, "w") as dst:
        for name in src.namelist():
            content = src.read(name)
            if name == "manifest.json":
                manifest = json.loads(content)
                manifest["format_version"] = 2
                content = json.dumps(seal_manifest(manifest, master)).encode()
            dst.writestr(name, content)
    return out.getvalue()


class TestMasterKey:
    async def test_first_run_generates_0600_key(
        self, data_dir: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING)
        rt = await open_runtime(make_settings(data_dir), clock)
        try:
            key_file = data_dir / "master.key"
            assert rt.loaded_key.source == "generated"
            assert not POSIX_MODES or stat.S_IMODE(key_file.stat().st_mode) == 0o600
            assert "BACK THIS FILE UP" in caplog.text
            assert rt.master_key.to_b64() not in caplog.text
        finally:
            await rt.close()
        rt = await open_runtime(make_settings(data_dir), clock)
        assert rt.loaded_key.source == "file"
        await rt.close()

    async def test_missing_key_fails_closed_without_wiping(self, data_dir: Path, clock: FakeClock) -> None:
        rt = await open_runtime(make_settings(data_dir), clock)
        await add_credential(rt.sessionmaker, rt.master_key, clock)
        await rt.close()
        (data_dir / "master.key").rename(data_dir / "elsewhere.key")
        with pytest.raises(MasterKeyError) as info:
            await open_runtime(make_settings(data_dir), clock)
        assert info.value.code == "master_key_missing"
        assert not (data_dir / "master.key").exists()  # no new key generated
        (data_dir / "elsewhere.key").rename(data_dir / "master.key")
        rt = await open_runtime(make_settings(data_dir), clock)
        assert (await _secrets(rt.sessionmaker, rt.master_key)) == {"main": SECRET}
        await rt.close()

    async def test_wrong_key_fails_closed(self, data_dir: Path, clock: FakeClock) -> None:
        rt = await open_runtime(make_settings(data_dir), clock)
        await rt.close()
        wrong = MasterKey.generate()
        with pytest.raises(MasterKeyError) as info:
            await open_runtime(make_settings(data_dir, master_key=wrong.to_b64()), clock)
        assert info.value.code == "master_key_mismatch"
        assert wrong.to_b64() not in str(info.value)

    async def test_env_key(self, data_dir: Path, clock: FakeClock) -> None:
        key = MasterKey.generate()
        rt = await open_runtime(make_settings(data_dir, master_key=key.to_b64()), clock)
        assert rt.loaded_key.source == "env" and rt.master_key == key
        assert not (data_dir / "master.key").exists()
        await rt.close()


class TestRotation:
    async def test_round_trip(self, data_dir: Path, clock: FakeClock) -> None:
        settings = make_settings(data_dir)
        rt = await open_runtime(settings, clock)
        await add_credential(rt.sessionmaker, rt.master_key, clock, name="a", secret=SECRET)
        await add_credential(rt.sessionmaker, rt.master_key, clock, name="b", secret=SECRET + "-two")
        old = rt.loaded_key
        new = MasterKey.generate()
        report = await rotate_master_key(
            rt.engine,
            rt.sessionmaker,
            old,
            new,
            key_file=settings.resolved_master_key_file,
            backups_dir=settings.backups_dir,
            clock=clock,
        )
        await rt.close()
        assert report.credentials == 2 and report.new_kek_id == new.kek_id
        assert report.backup_path.exists() and report.key_backup_path and report.key_backup_path.exists()
        assert MasterKey.from_b64(report.key_backup_path.read_text()) == old.key
        assert not POSIX_MODES or stat.S_IMODE(report.key_backup_path.stat().st_mode) == 0o600
        rt = await open_runtime(settings, clock)
        try:
            assert rt.master_key == new
            assert await _secrets(rt.sessionmaker, rt.master_key) == {"a": SECRET, "b": SECRET + "-two"}
            async with rt.sessionmaker() as db:
                assert (await db.get(MasterKeyState, 1)).kek_id == new.kek_id  # type: ignore[union-attr]
                actions = (await db.execute(select(AuditEvent.action))).scalars().all()
                assert "master_key.rotate" in actions
        finally:
            await rt.close()

    async def test_refuses_with_wrong_old_key_and_changes_nothing(
        self, data_dir: Path, clock: FakeClock
    ) -> None:
        rt = await open_runtime(make_settings(data_dir), clock)
        await add_credential(rt.sessionmaker, rt.master_key, clock)
        with pytest.raises(RotationError):
            await rewrap_all(rt.sessionmaker, MasterKey.generate(), MasterKey.generate(), clock=clock)
        with pytest.raises(RotationError, match="identical"):
            await rewrap_all(rt.sessionmaker, rt.master_key, rt.master_key, clock=clock)
        assert await _secrets(rt.sessionmaker, rt.master_key) == {"main": SECRET}
        await rt.close()

    async def test_refuses_on_corrupt_credential(self, data_dir: Path, clock: FakeClock) -> None:
        settings = make_settings(data_dir)
        rt = await open_runtime(settings, clock)
        await add_credential(rt.sessionmaker, rt.master_key, clock, name="good")
        bad_id = await add_credential(rt.sessionmaker, rt.master_key, clock, name="bad")
        async with rt.sessionmaker() as db:
            row = await db.get(Credential, bad_id)
            assert row is not None
            row.secret_ciphertext = b"\x00" + row.secret_ciphertext[1:]
            await db.commit()
        with pytest.raises(RotationError, match=bad_id):
            await rotate_master_key(
                rt.engine,
                rt.sessionmaker,
                rt.loaded_key,
                MasterKey.generate(),
                key_file=settings.resolved_master_key_file,
                backups_dir=settings.backups_dir,
                clock=clock,
            )
        pending = settings.resolved_master_key_file.with_name("master.key" + PENDING_SUFFIX)
        assert not pending.exists()
        async with rt.sessionmaker() as db:
            assert (await db.get(MasterKeyState, 1)).kek_id == rt.master_key.kek_id  # type: ignore[union-attr]
        await rt.close()

    async def test_interrupted_rotation_is_completed_on_startup(
        self, data_dir: Path, clock: FakeClock
    ) -> None:
        settings = make_settings(data_dir)
        rt = await open_runtime(settings, clock)
        await add_credential(rt.sessionmaker, rt.master_key, clock)
        new = MasterKey.generate()
        # Simulate a crash after the DB commit but before the key file was promoted.
        write_key_file(settings.resolved_master_key_file.with_name("master.key" + PENDING_SUFFIX), new)
        await rewrap_all(rt.sessionmaker, rt.master_key, new, clock=clock)
        await rt.close()
        rt = await open_runtime(settings, clock)
        assert rt.master_key == new
        assert await _secrets(rt.sessionmaker, rt.master_key) == {"main": SECRET}
        await rt.close()


class TestBackup:
    async def _populated(self, data_dir: Path, clock: FakeClock):  # type: ignore[no-untyped-def]
        rt = await open_runtime(make_settings(data_dir), clock)
        await add_credential(rt.sessionmaker, rt.master_key, clock)
        return rt

    async def test_round_trip(self, tmp_path: Path, data_dir: Path, clock: FakeClock) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.zip"
        info = await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        await rt.close()
        assert info.row_counts["credentials"] == 1
        assert not POSIX_MODES or stat.S_IMODE(archive.stat().st_mode) == 0o600
        raw = archive.read_bytes()
        assert raw.startswith(ENVELOPE_MAGIC) and is_encrypted_archive(archive)
        # Nothing of the zip is visible in the file: no member names, no manifest, no table rows.
        for marker in (b"manifest.json", b"tables/", b"credentials", b"schema_revision", b"PK\x03\x04"):
            assert marker not in raw
        with zipfile.ZipFile(io.BytesIO(decrypt_archive(archive, rt.master_key))) as z:
            blob = b"".join(z.read(n) for n in z.namelist())
            assert "master.key" not in " ".join(z.namelist())
            assert json.loads(z.read("manifest.json"))["format_version"] == 3
        assert SECRET.encode() not in blob and SECRET.encode() not in raw
        assert rt.master_key.to_b64().encode() not in blob + raw
        data = read_backup(archive, rt.master_key)
        target = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'restored.db'}")
        try:
            counts = await restore_backup(target, data, rt.master_key, clock=clock)
            assert counts["credentials"] == 1
            assert await _secrets(create_sessionmaker(target), rt.master_key) == {"main": SECRET}
            with pytest.raises(BackupError, match="not empty"):
                await restore_backup(target, data, rt.master_key, clock=clock)
            await restore_backup(target, data, rt.master_key, clock=clock, force=True)
            async with create_sessionmaker(target)() as db:
                assert (await db.execute(select(func.count()).select_from(Credential))).scalar_one() == 1
        finally:
            await target.dispose()

    async def test_restore_requires_matching_key(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock
    ) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.zip"
        await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        await rt.close()
        target = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'restored.db'}")
        try:
            wrong = MasterKey.generate()
            with pytest.raises(BackupError, match="does not match"):
                await restore_backup(target, read_backup(archive, wrong), wrong, clock=clock)
        finally:
            await target.dispose()
        assert not (tmp_path / "restored.db").exists() or (tmp_path / "restored.db").stat().st_size == 0

    async def test_tampered_archive_rejected(self, tmp_path: Path, data_dir: Path, clock: FakeClock) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.klbak"
        await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        await rt.close()
        # Someone with the key changes a table inside the envelope without re-sealing the manifest.
        inner = io.BytesIO(decrypt_archive(archive, rt.master_key))
        changed = io.BytesIO()
        with zipfile.ZipFile(inner) as src, zipfile.ZipFile(changed, "w") as dst:
            for name in src.namelist():
                content = src.read(name)
                if name == "tables/projects.jsonl":
                    content += b'{"id":"X"}\n'
                dst.writestr(name, content)
        tampered = tmp_path / "t.klbak"
        encrypt_archive(changed.getvalue(), tampered, rt.master_key)
        with pytest.raises(BackupError, match="checksum"):
            read_backup(tampered, rt.master_key)
        with pytest.raises(BackupError):
            read_backup(tmp_path / "missing.zip", rt.master_key)

    async def test_envelope_detects_flipped_truncated_and_extended_files(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock
    ) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.klbak"
        await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        await rt.close()
        raw = archive.read_bytes()
        kek = rt.master_key.kek_id.encode()
        variants = {
            "flipped body": raw[:-20] + bytes([raw[-20] ^ 1]) + raw[-19:],
            "truncated": raw[:-1],
            "dropped last segment": raw[: len(raw) - 100],
            "extended": raw + b"\x00" * 40,
            # the header is the AAD of every segment: changing it (still valid JSON) breaks every segment
            "edited header": raw.replace(kek, b"0" * len(kek), 1),
            "not a backup": b"hello world",
        }
        for name, content in variants.items():
            bad = tmp_path / f"{name.replace(' ', '-')}.klbak"
            bad.write_bytes(content)
            with pytest.raises(BackupError, match=r"authentication failed|not a Keyladder|invalid"):
                read_backup(bad, rt.master_key)

    async def test_wrong_key_is_named_in_the_error(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock
    ) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.klbak"
        await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        await rt.close()
        wrong = MasterKey.generate()
        with pytest.raises(BackupError, match=f"master key \\(id {wrong.kek_id}\\) does not match"):
            read_backup(archive, wrong)

    async def test_two_backups_use_different_keys_and_nonces(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock
    ) -> None:
        rt = await self._populated(data_dir, clock)
        a, b = tmp_path / "a.klbak", tmp_path / "b.klbak"
        await create_backup(rt.engine, rt.sessionmaker, a, clock=clock, master=rt.master_key)
        await create_backup(rt.engine, rt.sessionmaker, b, clock=clock, master=rt.master_key)
        await rt.close()
        header_a = json.loads(_header(a.read_bytes()))
        header_b = json.loads(_header(b.read_bytes()))
        assert header_a["salt"] != header_b["salt"] and header_a["nonce_prefix"] != header_b["nonce_prefix"]
        assert header_a["kdf_info"] == "keyladder:backup-archive-encryption"
        assert decrypt_archive(a, rt.master_key) == decrypt_archive(b, rt.master_key)

    async def test_backups_of_the_same_data_are_identical_whatever_the_wall_clock(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Zip entries carry the backup's time, not the wall clock (CI once saw two backups 2 s apart)."""
        import time

        rt = await self._populated(data_dir, clock)
        a, b = tmp_path / "a.klbak", tmp_path / "b.klbak"
        await create_backup(rt.engine, rt.sessionmaker, a, clock=clock, master=rt.master_key)
        later = time.time() + 3600
        monkeypatch.setattr(time, "time", lambda: later)
        await create_backup(rt.engine, rt.sessionmaker, b, clock=clock, master=rt.master_key)
        monkeypatch.undo()
        await rt.close()
        assert decrypt_archive(a, rt.master_key) == decrypt_archive(b, rt.master_key)

    async def test_legacy_unencrypted_v2_archive_still_restores_with_a_warning(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
    ) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.klbak"
        await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        await rt.close()
        legacy = tmp_path / "legacy.zip"
        legacy.write_bytes(_as_v2_zip(decrypt_archive(archive, rt.master_key), rt.master_key))
        with caplog.at_level(logging.WARNING, logger="keyladder.services.backup"):
            data = read_backup(legacy, rt.master_key)
        assert data.encrypted is False and "unencrypted format v2" in caplog.text
        target = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'restored.db'}")
        try:
            counts = await restore_backup(target, data, rt.master_key, clock=clock)
            assert counts["credentials"] == 1
            assert await _secrets(create_sessionmaker(target), rt.master_key) == {"main": SECRET}
        finally:
            await target.dispose()
        # A v2 zip is still authenticated: the wrong key is refused.
        with pytest.raises(BackupError, match="does not match"):
            read_backup(legacy, MasterKey.generate())

    async def test_refuses_to_overwrite(self, tmp_path: Path, data_dir: Path, clock: FakeClock) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.zip"
        archive.write_text("existing")
        with pytest.raises(FileExistsError):
            await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        assert archive.read_text() == "existing"
        await rt.close()

    @pytest.mark.postgres
    async def test_postgres_round_trip(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock, pg_clean_url: str
    ) -> None:
        rt = await self._populated(data_dir, clock)
        archive = tmp_path / "b.zip"
        await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
        await rt.close()
        target = create_engine(pg_clean_url)
        try:
            await restore_backup(target, read_backup(archive, rt.master_key), rt.master_key, clock=clock)
            assert await _secrets(create_sessionmaker(target), rt.master_key) == {"main": SECRET}
        finally:
            await target.dispose()


class TestEnvImport:
    async def test_idempotent_and_conflict(
        self, data_dir: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        rt = await open_runtime(make_settings(data_dir), clock)
        env = {
            "KEYLADDER_CREDENTIAL__OPENAI__MAIN": SECRET,
            "KEYLADDER_CREDENTIAL__NOPE__X": "sk-whatever-123456789",
        }
        try:
            first = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ=env
            )
            outcomes = {r.variable: r.outcome for r in first}
            assert outcomes == {
                "KEYLADDER_CREDENTIAL__OPENAI__MAIN": "created",
                "KEYLADDER_CREDENTIAL__NOPE__X": "invalid",
            }
            again = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ=env
            )
            assert {r.outcome for r in again if r.provider_slug == "openai"} == {"unchanged"}
            changed = {"KEYLADDER_CREDENTIAL__OPENAI__MAIN": SECRET + "-rotated"}
            conflict = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ=changed
            )
            assert conflict[0].outcome == "conflict"
            assert await _secrets(rt.sessionmaker, rt.master_key) == {"main": SECRET}
            updated = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=True, environ=changed
            )
            assert updated[0].outcome == "updated"
            assert await _secrets(rt.sessionmaker, rt.master_key) == {"main": SECRET + "-rotated"}
        finally:
            await rt.close()
        assert SECRET not in caplog.text
        assert "KEYLADDER_CREDENTIAL__OPENAI__MAIN" in caplog.text

    async def test_dotenv_file_and_hyphenated_slug(
        self, tmp_path: Path, data_dir: Path, clock: FakeClock
    ) -> None:
        from keyladder.services.providers import try_load_profiles

        slugs = {p.slug for p in try_load_profiles()[0]}
        hyphenated = next((s for s in sorted(slugs) if "-" in s), None)
        env_file = tmp_path / ".env"
        lines = ["KEYLADDER_CREDENTIAL__GROQ__FROMFILE=gsk_abcdefghijklmnopqrstuvwxyz"]
        if hyphenated:
            lines.append(
                f"KEYLADDER_CREDENTIAL__{hyphenated.replace('-', '_').upper()}__K1=secret-value-123456"
            )
        env_file.write_text("\n".join(lines) + "\n")
        rt = await open_runtime(make_settings(data_dir), clock)
        try:
            results = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ={}, env_file=env_file
            )
            created = {(r.provider_slug, r.name) for r in results if r.outcome == "created"}
            assert ("groq", "fromfile") in created
            if hyphenated:
                assert (hyphenated, "k1") in created
        finally:
            await rt.close()


class TestBackupRetention:
    def test_prune_keeps_the_newest_automatic_backups_only(self, tmp_path: Path) -> None:
        names = [
            "keyladder-backup-20260101T000000Z.zip",  # format v2 name
            "keyladder-backup-20260102T000000Z.klbak",
            "keyladder-backup-20260103T000000Z.klbak",
            "keyladder-backup-20260104T000000Z.klbak",
            "pre-rotation-20251231T000000000000Z.klbak",  # safety copies are never pruned
            "pre-restore-20251231T000000000000Z.zip",
            "my-own-name.klbak",
            "keyladder-backup-latest.klbak",  # no timestamp: not ours
        ]
        for name in names:
            (tmp_path / name).write_bytes(b"x")
        removed = prune_backups(tmp_path, 2)
        assert [p.name for p in removed] == names[:2]
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(names[2:])
        assert prune_backups(tmp_path, 2) == []
        with pytest.raises(BackupError, match="at least 1"):
            prune_backups(tmp_path, 0)
