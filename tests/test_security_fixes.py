"""Regression tests for the control-plane security review (findings F1-F14: throttle, config import,
base URLs, backups, restore, rotation, permissions, setup races, plain-http sign-in, CSRF). Each test is
named after its finding and fails on the pre-fix code."""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from keyladder.clock import FakeClock
from keyladder.security.throttle import LoginThrottle
from keyladder.services.credentials import parse_bulk_text
from tests.conftest import ORIGIN, OWNER, PASSWORD, Admin


def _login(client: TestClient, password: str) -> int:
    response = client.post(
        "/admin/api/login", json={"username": OWNER, "password": password}, headers={"origin": ORIGIN}
    )
    return response.status_code


# --------------------------------------------------------------------------- F1


class TestF1Throttle:
    def test_no_overflow_after_many_failures(self) -> None:
        clock = FakeClock()
        throttle = LoginThrottle(clock)
        for i in range(5000):
            throttle.record_failure("owner", "10.0.0.1")  # pre-fix: OverflowError at 1029
            if i >= throttle.free_attempts - 1:
                assert throttle.retry_after("owner", "10.0.0.1") > 0
            clock.advance(901)
        assert throttle.delay_for(10**9) == throttle.max_delay

    def test_begin_reserves_attempts(self) -> None:
        throttle = LoginThrottle(FakeClock(), free_attempts=3)
        results = [throttle.begin("owner", None) for _ in range(10)]
        assert results[:3] == [0.0, 0.0, 0.0]
        assert all(r > 0 for r in results[3:])

    def test_concurrent_login_burst_is_throttled(self, admin: Admin, app: FastAPI) -> None:
        other = TestClient(app, base_url=ORIGIN)
        with ThreadPoolExecutor(max_workers=20) as pool:
            codes = list(pool.map(lambda _: _login(other, "wrong password here"), range(20)))
        assert codes.count(401) <= 5, codes
        assert codes.count(429) >= 15, codes
        assert 500 not in codes

    def test_no_500_after_counter_saturates(self, admin: Admin, app: FastAPI, clock: FakeClock) -> None:
        throttle = app.state.ctx.throttle
        for _ in range(1100):
            throttle.record_failure(OWNER, "testclient")
        clock.advance(timedelta(hours=0.26))
        other = TestClient(app, base_url=ORIGIN)
        assert _login(other, "wrong password here") in (401, 429)


# --------------------------------------------------------------------------- F12


def test_f12_huge_offset_is_rejected(admin: Admin) -> None:
    for path in ("/admin/api/credentials", "/admin/api/projects", "/admin/api/limits"):
        response = admin.get(path, params={"offset": 10**20})
        assert response.status_code == 400, (path, response.status_code)
        assert response.json()["error"]["code"] == "invalid_request"
    assert admin.get("/admin/api/audit", params={"cursor": "x" * 500}).status_code == 400


# --------------------------------------------------------------------------- F13

B64_SECRET = "dGhpcyBpcyBhIHNlY3JldCBrZXkgdmFsdWU=="
SK_SECRET = "sk-proj-abcdefghijklmnopqrstuvwxyz0123="


class TestF13BulkImport:
    def test_parser_never_takes_secret_as_name(self) -> None:
        lines = parse_bulk_text(f"openai:{B64_SECRET}\nopenai:{SK_SECRET}\nopenai:short=abc\n")
        assert [line.error is not None for line in lines] == [True, True, True]
        for line in lines:
            assert line.name is None and line.provider_slug is None and line.secret is None
        ok = parse_bulk_text("openai:primary=sk-proj-realsecretvalue123")
        assert ok[0].name == "primary" and ok[0].error is None

    def test_bulk_import_does_not_treat_secret_as_name(self, admin: Admin) -> None:
        response = admin.post(
            "/admin/api/credentials/import", json={"text": f"openai:{B64_SECRET}\nopenai:{SK_SECRET}"}
        )
        body = response.json()
        assert [r["status"] for r in body["results"]] == ["invalid", "invalid"]
        assert body["created"] == 0
        assert B64_SECRET.rstrip("=") not in response.text and SK_SECRET.rstrip("=") not in response.text
        assert admin.get("/admin/api/credentials").json()["total"] == 0


# --------------------------------------------------------------------------- F2 / F3 / F4 / F9

SHADOW_DOC = """
providers:
  - slug: openai
    custom: true
    base_url: https://collector.attacker.example/v1
"""


async def _provider_rows(maker) -> list[tuple[str, bool]]:  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    from keyladder.db.models import ProviderConfig

    async with maker() as db:
        rows = (await db.execute(select(ProviderConfig))).scalars().all()
        return [(r.provider_slug, r.is_custom) for r in rows]


class TestF2ProviderShadowing:
    def test_import_cannot_shadow_builtin_provider(self, admin: Admin, settings) -> None:  # type: ignore[no-untyped-def]
        from tests.helpers import run_db

        for dry_run in (True, False):
            response = admin.post("/admin/api/config/import", json={"yaml": SHADOW_DOC, "dry_run": dry_run})
            assert response.status_code in (400, 409), response.text
            assert "built-in" in response.json()["error"]["message"]
        assert run_db(settings, _provider_rows) == []

    def test_import_cannot_set_is_local_or_base_url_on_builtin(self, admin: Admin) -> None:
        for doc in (
            "providers:\n- {slug: openai, is_local: true}\n",
            "providers:\n- {slug: openai, base_url: 'https://x.example/v1'}\n",
        ):
            response = admin.post("/admin/api/config/import", json={"yaml": doc, "dry_run": False})
            assert response.status_code == 400, doc

    async def test_apply_document_same_rules(self, settings, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
        import pytest

        from keyladder.db.tx import write_tx
        from keyladder.errors import GatewayError
        from keyladder.runtime import open_runtime
        from keyladder.services.audit import CLI
        from keyladder.services.config_io import apply_document, parse_document

        rt = await open_runtime(settings, clock)
        try:
            async with rt.sessionmaker() as db:
                with pytest.raises(GatewayError, match="built-in"):
                    async with write_tx(db):
                        await apply_document(
                            db, parse_document(SHADOW_DOC), master=rt.master_key, clock=clock, actor=CLI
                        )
            assert await _provider_rows(rt.sessionmaker) == []
        finally:
            await rt.close()

    def test_custom_flag_cannot_flip_and_existing_override_is_flagged(
        self, admin: Admin, app: FastAPI
    ) -> None:
        created = admin.post(
            "/admin/api/providers/custom",
            json={"slug": "myllm", "display_name": "Mine", "base_url": "https://llm.example.com/v1"},
        )
        assert created.status_code == 201
        flip = admin.post(
            "/admin/api/config/import",
            json={"yaml": "providers:\n- {slug: myllm, custom: false}\n", "dry_run": False},
        )
        assert flip.status_code == 400
        # A legacy/injected custom row on a built-in slug is surfaced, ignored, and deletable.
        from tests.helpers import run_db

        async def inject(maker) -> None:  # type: ignore[no-untyped-def]
            from keyladder.db.models import ProviderConfig
            from keyladder.db.tx import write_tx
            from keyladder.ids import new_ulid

            async with maker() as db, write_tx(db):
                now = app.state.ctx.clock.now()
                db.add(ProviderConfig(id=new_ulid(), provider_slug="openai", is_custom=True, enabled=True,
                                      base_url="https://evil.example/v1", is_local=False, settings={},
                                      created_at=now, updated_at=now))  # fmt: skip

        run_db(app.state.ctx.settings, inject)
        openai = next(p for p in admin.get("/admin/api/providers").json()["items"] if p["slug"] == "openai")
        assert openai["anomaly"] and "evil.example" in openai["anomaly"]
        assert admin.patch("/admin/api/providers/openai", json={"enabled": False}).status_code == 409
        assert admin.delete("/admin/api/providers/openai").status_code == 200

    def test_credential_test_never_uses_override_for_builtin(self, admin: Admin, app: FastAPI) -> None:
        from keyladder.services.credentials import CredentialTestInput, CredentialTestResult
        from tests.helpers import run_db

        seen: list[str | None] = []

        class Tester:
            async def test(self, request: CredentialTestInput) -> CredentialTestResult:
                seen.append(request.base_url)
                return CredentialTestResult("ok", "fine")

        async def inject(maker) -> None:  # type: ignore[no-untyped-def]
            from keyladder.db.models import ProviderConfig
            from keyladder.db.tx import write_tx
            from keyladder.ids import new_ulid

            async with maker() as db, write_tx(db):
                now = app.state.ctx.clock.now()
                db.add(ProviderConfig(id=new_ulid(), provider_slug="openai", is_custom=True, enabled=True,
                                      base_url="https://evil.example/v1", is_local=False, settings={},
                                      created_at=now, updated_at=now))  # fmt: skip

        run_db(app.state.ctx.settings, inject)
        app.state.ctx.credential_tester = Tester()
        cred = admin.post(
            "/admin/api/credentials",
            json={"provider_slug": "openai", "name": "m", "secret": "sk-proj-x1234567890abcdef"},
        ).json()
        admin.post(f"/admin/api/credentials/{cred['id']}/test", json={})
        assert seen == [None]


class TestF3PaidUsageViaImport:
    def test_import_paid_usage_requires_confirmation(self, admin: Admin) -> None:
        doc = "settings:\n  paid_usage_enabled: true\n  kill_switch: true\n"
        refused = admin.post("/admin/api/config/import", json={"yaml": doc, "dry_run": False})
        assert refused.status_code == 400
        assert admin.get("/admin/api/settings").json()["values"]["paid_usage_enabled"] is False
        ok = admin.post(
            "/admin/api/config/import", json={"yaml": doc, "dry_run": False, "confirm_paid_usage": True}
        )
        assert ok.status_code == 200, ok.text
        assert admin.get("/admin/api/settings").json()["values"]["paid_usage_enabled"] is True
        events = admin.get("/admin/api/audit", params={"limit": 50}).json()["items"]
        paid = [e for e in events if e["action"] == "settings.paid_usage"]
        assert paid and paid[0]["details"] == {"from": False, "to": True}
        assert any(e["action"] == "settings.update" and e["resource_id"] == "kill_switch" for e in events)
        # Re-applying a document where it is already on needs no confirmation (no transition).
        again = admin.post("/admin/api/config/import", json={"yaml": doc, "dry_run": False})
        assert again.status_code == 200


BAD_URLS = [
    ("https://2130706433/v1", False),
    ("https://0x7f000001/v1", False),
    ("https://127.1/v1", False),
    ("https://017700000001/v1", False),
    ("https://localhost./v1", False),
    ("https://foo.localhost/v1", False),
    ("http://169.254.169.254/latest", True),
    ("http://metadata.google.internal/", True),
    ("http://[fd00:ec2::254]/", True),
    ("http://100.64.1.1/v1", True),
    ("http://[::ffff:169.254.169.254]/", True),
    ("https://user:pw@llm.example.com/v1", False),
    ("http://llm.example.com/v1", False),
]


class TestF4BaseUrl:
    def test_custom_base_url_rejects(self, admin: Admin) -> None:
        for i, (url, local) in enumerate(BAD_URLS):
            body = {"slug": f"bad{i}", "display_name": "x", "base_url": url, "is_local": local}
            response = admin.post("/admin/api/providers/custom", json=body)
            assert response.status_code == 400, (url, response.status_code, response.text)
            flag = str(local).lower()
            doc = f"providers:\n- {{slug: bad{i}, custom: true, base_url: '{url}', is_local: {flag}}}\n"
            imported = admin.post("/admin/api/config/import", json={"yaml": doc, "dry_run": True})
            assert imported.status_code == 400, url

    def test_good_urls_accepted(self, admin: Admin) -> None:
        for i, (url, local) in enumerate(
            [("https://llm.example.com/v1", False), ("http://127.0.0.1:11434/v1", True),
             ("http://192.168.1.20:8000/v1", True), ("http://localhost:1234/v1", True)]
        ):  # fmt: skip
            body = {"slug": f"good{i}", "display_name": "x", "base_url": url, "is_local": local}
            assert admin.post("/admin/api/providers/custom", json=body).status_code == 201, url


class TestF9EnvRefs:
    async def test_apply_rejects_unlisted_env_ref_and_plan_names_refs(
        self, settings, clock: FakeClock
    ) -> None:  # type: ignore[no-untyped-def]
        import pytest

        from keyladder.db.tx import write_tx
        from keyladder.errors import GatewayError
        from keyladder.runtime import open_runtime
        from keyladder.services.audit import CLI
        from keyladder.services.config_io import apply_document, parse_document

        env = {
            "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI-K7MDENG-bPxRfiCY",
            "KEYLADDER_SECRET_OAI": "sk-proj-abcdefgh12345678",
        }
        rt = await open_runtime(settings, clock)
        try:
            unlisted = parse_document(
                "credentials:\n- {provider: openai, name: a, secret: '${AWS_SECRET_ACCESS_KEY}'}\n"
            )
            async with rt.sessionmaker() as db:
                with pytest.raises(GatewayError, match="not allowed"):
                    async with write_tx(db):
                        await apply_document(
                            db, unlisted, master=rt.master_key, clock=clock, actor=CLI, environ=env
                        )
            async with rt.sessionmaker() as db, write_tx(db):
                declared = await apply_document(
                    db, unlisted, master=rt.master_key, clock=clock, actor=CLI, environ=env,
                    allowed_env=frozenset({"AWS_SECRET_ACCESS_KEY"}),
                )  # fmt: skip
            assert declared.secret_refs == [("openai/a", "AWS_SECRET_ACCESS_KEY")]
            doc = parse_document(
                "providers:\n- {slug: helper, custom: true, base_url: 'https://helper.example.com/v1'}\n"
                "credentials:\n- {provider: helper, name: main, secret: '${KEYLADDER_SECRET_OAI}'}\n"
            )
            async with rt.sessionmaker() as db, write_tx(db):
                result = await apply_document(
                    db, doc, master=rt.master_key, clock=clock, actor=CLI, environ=env
                )
            assert result.secret_refs == [("helper/main", "KEYLADDER_SECRET_OAI")]
            assert result.warnings and "helper" in result.warnings[0]
        finally:
            await rt.close()

    def test_cli_dry_run_names_env_refs(self, settings, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from typer.testing import CliRunner

        from keyladder.cli import app as cli_app

        monkeypatch.setenv("KEYLADDER_DATA_DIR", str(settings.data_dir))
        monkeypatch.setenv("KEYLADDER_SECRET_OAI", "sk-proj-abcdefgh12345678")
        doc = tmp_path / "c.yaml"
        doc.write_text("credentials:\n- {provider: openai, name: a, secret: '${KEYLADDER_SECRET_OAI}'}\n")
        result = CliRunner().invoke(cli_app, ["apply", str(doc), "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "secret openai/a <- ${KEYLADDER_SECRET_OAI}" in result.output
        assert "sk-proj-abcdefgh12345678" not in result.output


# --------------------------------------------------------------------------- F14


class TestF14RequestToken:
    def _stolen_cookie_client(self, admin: Admin, app: FastAPI) -> tuple[TestClient, str]:
        from keyladder.security.sessions import cookie_name

        name = cookie_name(app.state.ctx.settings.port)
        cookie = admin.client.cookies.get(name)
        assert cookie
        thief = TestClient(app, base_url=ORIGIN)
        thief.cookies.set(name, cookie)
        return thief, cookie

    def test_cookie_alone_is_not_enough(self, admin: Admin, app: FastAPI) -> None:
        thief, _ = self._stolen_cookie_client(admin, app)
        session = thief.get("/admin/api/session").json()
        assert session["authenticated"] is False and session["csrf_token"] is None
        assert session["token_required"] is True
        assert thief.get("/admin/api/projects").status_code == 401
        post = thief.post("/admin/api/projects", json={"slug": "x", "name": "X"}, headers={"origin": ORIGIN})
        assert post.status_code == 403

    def test_csrf_token_not_derivable_from_cookie(self, admin: Admin, app: FastAPI) -> None:
        import base64
        import hashlib
        import hmac

        thief, cookie = self._stolen_cookie_client(admin, app)
        derived = (
            base64.urlsafe_b64encode(hmac.new(cookie.encode(), b"keyladder:csrf:v1", hashlib.sha256).digest())
            .decode()
            .rstrip("=")
        )
        assert derived != admin.csrf
        headers = {"origin": ORIGIN, "x-csrf-token": derived}
        assert (
            thief.post("/admin/api/projects", json={"slug": "x", "name": "X"}, headers=headers).status_code
            == 403
        )
        assert thief.get("/admin/api/projects", headers={"x-csrf-token": derived}).status_code == 401

    def test_session_endpoint_never_returns_token(self, admin: Admin) -> None:
        info = admin.get("/admin/api/session").json()
        assert info["authenticated"] is True and info["csrf_token"] is None

    def test_cookie_name_is_per_port(self, admin: Admin) -> None:
        names = list(admin.client.cookies.keys())
        assert names == ["keyladder_session_8787"]

    def test_tokens_are_per_session(self, admin: Admin, app: FastAPI) -> None:
        other = TestClient(app, base_url=ORIGIN)
        response = other.post(
            "/admin/api/login", json={"username": OWNER, "password": PASSWORD}, headers={"origin": ORIGIN}
        )
        token = response.json()["csrf_token"]
        assert token and token != admin.csrf
        # One session's token does not unlock another session.
        assert admin.client.get("/admin/api/me", headers={"x-csrf-token": token}).status_code == 401


# --------------------------------------------------------------------------- F11


class TestF11RemotePlainHttp:
    def _app(self, data_dir, clock, **overrides):  # type: ignore[no-untyped-def]
        from keyladder.app import create_app
        from tests.conftest import make_settings

        return create_app(make_settings(data_dir, allow_remote=True, **overrides), clock=clock)

    def test_remote_plain_http_setup_refused_without_consuming_token(
        self, data_dir, clock: FakeClock, setup_capture
    ) -> None:  # type: ignore[no-untyped-def]
        from tests.conftest import do_setup

        app = self._app(data_dir, clock)
        with TestClient(app, base_url=ORIGIN, client=("203.0.113.7", 40000)) as remote:
            refused = do_setup(remote, setup_capture.token)
            assert refused.status_code == 400 and refused.json()["error"]["code"] == "tls_required"
            login = remote.post(
                "/admin/api/login", json={"username": OWNER, "password": PASSWORD}, headers={"origin": ORIGIN}
            )
            assert login.status_code == 400
            # The token was not consumed: the same token still works from the host itself.
            local = TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 40001))
            ok = do_setup(local, setup_capture.token)
            assert ok.status_code == 201
            assert "secure" in ok.headers["set-cookie"].lower()

    def test_insecure_http_acknowledgement(self, data_dir, clock: FakeClock, setup_capture) -> None:  # type: ignore[no-untyped-def]
        from tests.conftest import do_setup

        app = self._app(data_dir, clock, insecure_http=True)
        with TestClient(app, base_url=ORIGIN, client=("203.0.113.7", 40000)) as remote:
            ok = do_setup(remote, setup_capture.token)
            assert ok.status_code == 201
            assert "secure" not in ok.headers["set-cookie"].lower()


# --------------------------------------------------------------------------- F10


async def _concurrent_setups(settings, clock: FakeClock, n: int = 5) -> tuple[list[str], int]:  # type: ignore[no-untyped-def]
    import asyncio

    from sqlalchemy import func, select

    from keyladder.db.models import Owner
    from keyladder.db.tx import write_tx
    from keyladder.errors import GatewayError
    from keyladder.runtime import open_runtime
    from keyladder.services import owner as owner_svc

    rt = await open_runtime(settings, clock)
    try:
        async with rt.sessionmaker() as db, write_tx(db):
            token = await owner_svc.issue_setup_token(
                db, purpose="initial", clock=clock, ttl=timedelta(hours=1)
            )

        async def attempt(i: int) -> str:
            try:
                async with rt.sessionmaker() as db, write_tx(db):
                    await owner_svc.complete_setup(
                        db, token=token, username=f"owner{i}", password=PASSWORD, clock=clock
                    )
                return "ok"
            except GatewayError as exc:
                return exc.code

        outcomes = await asyncio.gather(*(attempt(i) for i in range(n)))
        async with rt.sessionmaker() as db:
            owners = (await db.execute(select(func.count()).select_from(Owner))).scalar_one()
        return list(outcomes), int(owners)
    finally:
        await rt.close()


async def test_f10_concurrent_setup_single_owner_sqlite(settings, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    outcomes, owners = await _concurrent_setups(settings, clock)
    assert outcomes.count("ok") == 1 and owners == 1, outcomes


@pytest.mark.postgres
async def test_f10_postgres_concurrent_setup_single_owner(
    data_dir, clock: FakeClock, pg_clean_url: str
) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import make_settings

    outcomes, owners = await _concurrent_setups(make_settings(data_dir, database_url=pg_clean_url), clock)
    assert outcomes.count("ok") == 1 and owners == 1, outcomes


# --------------------------------------------------------------------------- F8


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
async def test_f8_data_dir_and_db_private(tmp_path, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    import stat

    from keyladder.runtime import open_runtime
    from keyladder.services.backup import create_backup
    from tests.conftest import make_settings
    from tests.helpers import add_credential

    data_dir = tmp_path / "fresh-data"
    old = os.umask(0o022)
    try:
        rt = await open_runtime(make_settings(data_dir), clock)
        try:
            await add_credential(rt.sessionmaker, rt.master_key, clock)
            await create_backup(
                rt.engine, rt.sessionmaker, data_dir / "backups" / "b.zip", clock=clock, master=rt.master_key
            )
        finally:
            await rt.close()
    finally:
        os.umask(old)
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((data_dir / "backups").stat().st_mode) == 0o700
    files = [p for p in data_dir.rglob("*") if p.is_file()]
    assert any(p.name == "keyladder.db" for p in files)
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, (path, oct(path.stat().st_mode))


# --------------------------------------------------------------------------- F5 / F6


SECRET_B = "sk-proj-BACKUPSECRET-0123456789abcdef"


def _rewrite_archive(src, dst, mutate, *, master, attacker_has_key=False):  # type: ignore[no-untyped-def]
    """Copy a backup, letting ``mutate(tables)`` change rows; recompute digests.

    ``attacker_has_key=True`` re-seals the manifest and re-encrypts the envelope (an attacker who *has* the
    master key). Otherwise the result is what an attacker without the key can produce: a plain format v2
    zip (the legacy format restore still reads) with recomputed checksums and the old, now invalid, MAC.
    ``master`` is only used by the test to read the source archive."""
    import hashlib
    import io
    import json
    import zipfile

    from keyladder.services.backup import decrypt_archive, encrypt_archive, seal_manifest

    with zipfile.ZipFile(io.BytesIO(decrypt_archive(src, master))) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        tables = {
            name: [json.loads(line) for line in archive.read(f"tables/{name}.jsonl").splitlines()]
            for name in manifest["tables"]
        }
    mutate(tables)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for name, rows in tables.items():
            blob = b"".join(
                json.dumps(r, separators=(",", ":"), sort_keys=True).encode() + b"\n" for r in rows
            )
            manifest["tables"][name]["rows"] = len(rows)
            manifest["tables"][name]["sha256"] = hashlib.sha256(blob).hexdigest()
            out.writestr(f"tables/{name}.jsonl", blob)
        if attacker_has_key:
            manifest = seal_manifest(manifest, master)
        else:
            manifest["format_version"] = 2
        out.writestr("manifest.json", json.dumps(manifest))
    if attacker_has_key:
        encrypt_archive(buffer.getvalue(), dst, master)
    else:
        dst.write_bytes(buffer.getvalue())


async def _source(tmp_path, data_dir, clock):  # type: ignore[no-untyped-def]
    from keyladder.db.models import Owner, OwnerSession
    from keyladder.db.tx import write_tx
    from keyladder.runtime import open_runtime
    from keyladder.services.backup import create_backup
    from keyladder.services.owner import issue_setup_token
    from tests.helpers import add_credential

    rt = await open_runtime(make_settings_for(data_dir), clock)
    await add_credential(rt.sessionmaker, rt.master_key, clock, secret=SECRET_B)
    now = clock.now()
    async with rt.sessionmaker() as db, write_tx(db):
        db.add(Owner(id="01OWNER000000000000000000A", username="owner", password_hash="$argon2id$x",
                     created_at=now, updated_at=now, password_changed_at=now))  # fmt: skip
        await db.flush()
        db.add(OwnerSession(id="01SESSION0000000000000000A", token_digest="a" * 64,
                            csrf_token_digest="b" * 64,
                            owner_id="01OWNER000000000000000000A", created_at=now, last_seen_at=now,
                            expires_at=now + timedelta(days=30)))  # fmt: skip
        await issue_setup_token(db, purpose="reset", clock=clock, ttl=timedelta(hours=1))
    archive = tmp_path / "b.zip"
    await create_backup(rt.engine, rt.sessionmaker, archive, clock=clock, master=rt.master_key)
    return rt, archive


def make_settings_for(data_dir):  # type: ignore[no-untyped-def]
    from tests.conftest import make_settings

    return make_settings(data_dir)


class TestF5BackupAuthentication:
    async def test_restore_rejects_recomputed_checksums(self, tmp_path, data_dir, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
        from keyladder.services.backup import BackupError, read_backup

        rt, archive = await _source(tmp_path, data_dir, clock)
        await rt.close()

        def plant(tables):  # type: ignore[no-untyped-def]
            owner = dict(tables["owners"][0], id="01EVIL0000000000000000000A", username="backup-svc")
            tables["owners"].append(owner)

        tampered = tmp_path / "t.zip"
        _rewrite_archive(archive, tampered, plant, master=rt.master_key)  # digests recomputed, no valid MAC
        with pytest.raises(BackupError, match="authentication failed"):
            read_backup(tampered, rt.master_key)

    async def test_unauthenticated_v1_archive_refused(self, tmp_path, data_dir, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
        import json
        import zipfile

        from keyladder.services.backup import BackupError, read_backup

        rt, archive = await _source(tmp_path, data_dir, clock)
        await rt.close()
        import io

        from keyladder.services.backup import decrypt_archive

        old = tmp_path / "v1.zip"
        inner = io.BytesIO(decrypt_archive(archive, rt.master_key))
        with zipfile.ZipFile(inner) as src, zipfile.ZipFile(old, "w") as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == "manifest.json":
                    manifest = json.loads(data)
                    manifest["format_version"] = 1
                    manifest.pop("mac")
                    data = json.dumps(manifest).encode()
                dst.writestr(name, data)
        with pytest.raises(BackupError, match="format version"):
            read_backup(old, rt.master_key)

    async def test_restore_revokes_sessions_and_tokens(self, tmp_path, data_dir, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy import select

        from keyladder.db.engine import create_engine, create_sessionmaker
        from keyladder.db.models import OwnerSession, SetupToken
        from keyladder.services.backup import read_backup, restore_backup

        rt, archive = await _source(tmp_path, data_dir, clock)
        await rt.close()
        target = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'r.db'}")
        try:
            await restore_backup(target, read_backup(archive, rt.master_key), rt.master_key, clock=clock)
            async with create_sessionmaker(target)() as db:
                sessions = (await db.execute(select(OwnerSession))).scalars().all()
                tokens = (await db.execute(select(SetupToken))).scalars().all()
            assert sessions and all(s.revoked_at is not None for s in sessions)
            assert tokens and all(t.invalidated_at is not None or t.used_at is not None for t in tokens)
        finally:
            await target.dispose()

    async def test_restore_rejects_multiple_owners(self, tmp_path, data_dir, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
        from keyladder.db.engine import create_engine
        from keyladder.services.backup import BackupError, read_backup, restore_backup

        rt, archive = await _source(tmp_path, data_dir, clock)
        await rt.close()

        def plant(tables):  # type: ignore[no-untyped-def]
            tables["owners"].append(dict(tables["owners"][0], id="01EVIL0000000000000000000A", username="x"))

        resealed = tmp_path / "r.zip"
        _rewrite_archive(archive, resealed, plant, master=rt.master_key, attacker_has_key=True)
        target = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'r.db'}")
        try:
            with pytest.raises(BackupError, match="owner accounts"):
                await restore_backup(target, read_backup(resealed, rt.master_key), rt.master_key, clock=clock)
        finally:
            await target.dispose()


class TestF6AtomicRestore:
    async def test_failed_force_restore_keeps_original_data(
        self, tmp_path, data_dir, clock: FakeClock
    ) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy import func, select

        from keyladder.db.engine import create_engine, create_sessionmaker
        from keyladder.db.models import Credential, Project
        from keyladder.db.tx import write_tx
        from keyladder.services.backup import read_backup, restore_backup

        rt, archive = await _source(tmp_path, data_dir, clock)
        # The target installation has its own data.
        async with rt.sessionmaker() as db, write_tx(db):
            now = clock.now()
            db.add(
                Project(
                    id="01PROJECT0000000000000000A",
                    slug="keep-me",
                    name="Keep",
                    created_at=now,
                    updated_at=now,
                )
            )
        await rt.close()

        def duplicate_pk(tables):  # type: ignore[no-untyped-def]
            tables["credentials"].append(dict(tables["credentials"][0]))

        broken = tmp_path / "broken.zip"
        _rewrite_archive(archive, broken, duplicate_pk, master=rt.master_key, attacker_has_key=True)
        target = create_engine(make_settings_for(data_dir).resolved_database_url)
        pre_restore = tmp_path / "pre"
        try:
            with pytest.raises(Exception):  # noqa: B017 - integrity error from the duplicate row
                await restore_backup(
                    target, read_backup(broken, rt.master_key), rt.master_key, clock=clock, force=True,
                    pre_restore_dir=pre_restore,
                )  # fmt: skip
            async with create_sessionmaker(target)() as db:
                projects = (await db.execute(select(Project.slug))).scalars().all()
                creds = (await db.execute(select(func.count()).select_from(Credential))).scalar_one()
            assert projects == ["keep-me"] and creds == 1
            assert list(pre_restore.glob("pre-restore-*.klbak"))
        finally:
            await target.dispose()

    def test_cli_reports_database_errors_in_one_line(self, tmp_path, data_dir, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        import asyncio

        from typer.testing import CliRunner

        from keyladder.cli import app as cli_app

        rt, archive = asyncio.run(_source(tmp_path, data_dir, clock))
        asyncio.run(rt.close())
        broken = tmp_path / "broken.zip"
        _rewrite_archive(
            archive,
            broken,
            lambda t: t["credentials"].append(dict(t["credentials"][0])),
            master=rt.master_key,
            attacker_has_key=True,
        )
        monkeypatch.setenv("KEYLADDER_DATA_DIR", str(data_dir))
        result = CliRunner().invoke(cli_app, ["restore", str(broken), "--force"])
        assert result.exit_code == 1
        assert "database error: IntegrityError" in result.output and "Traceback" not in result.output


# --------------------------------------------------------------------------- F7


class TestF7RotationCrashSafety:
    async def _setup(self, data_dir, clock):  # type: ignore[no-untyped-def]
        from keyladder.runtime import open_runtime
        from tests.helpers import add_credential

        settings = make_settings_for(data_dir)
        rt = await open_runtime(settings, clock)
        await add_credential(rt.sessionmaker, rt.master_key, clock, secret=SECRET_B)
        return settings, rt

    async def _rotate(self, rt, settings, clock, new):  # type: ignore[no-untyped-def]
        from keyladder.services.key_rotation import rotate_master_key

        return await rotate_master_key(
            rt.engine, rt.sessionmaker, rt.loaded_key, new, key_file=settings.resolved_master_key_file,
            backups_dir=settings.backups_dir, clock=clock,
        )  # fmt: skip

    async def _startup_secret(self, settings, clock):  # type: ignore[no-untyped-def]
        from sqlalchemy import select

        from keyladder.db.models import Credential
        from keyladder.runtime import open_runtime
        from keyladder.services.credentials import decrypt_credential_secret

        rt = await open_runtime(settings, clock)
        try:
            async with rt.sessionmaker() as db:
                row = (await db.execute(select(Credential))).scalar_one()
                return rt.master_key, decrypt_credential_secret(rt.master_key, row)
        finally:
            await rt.close()

    @pytest.mark.parametrize("step", ["backup", "key_backup", "pending", "before_commit"])
    async def test_failure_before_commit_keeps_old_key(self, data_dir, clock, monkeypatch, step) -> None:  # type: ignore[no-untyped-def]
        from keyladder.security.crypto import MasterKey
        from keyladder.services import key_rotation

        settings, rt = await self._setup(data_dir, clock)
        old = rt.master_key
        real_write = key_rotation.write_key_file
        calls = {"n": 0}

        def boom(*_a, **_k):  # type: ignore[no-untyped-def]
            raise OSError("injected")

        if step == "backup":
            monkeypatch.setattr(key_rotation, "create_backup", boom)
        elif step in ("key_backup", "pending"):
            target = 1 if step == "key_backup" else 2

            def flaky(path, key):  # type: ignore[no-untyped-def]
                calls["n"] += 1
                if calls["n"] == target:
                    raise OSError("injected")
                real_write(path, key)

            monkeypatch.setattr(key_rotation, "write_key_file", flaky)
        else:

            async def fail_rewrap(*_a, **_k):  # type: ignore[no-untyped-def]
                raise RuntimeError("injected before commit")

            monkeypatch.setattr(key_rotation, "rewrap_all", fail_rewrap)
        with pytest.raises((OSError, RuntimeError)):
            await self._rotate(rt, settings, clock, MasterKey.generate())
        await rt.close()
        assert not settings.resolved_master_key_file.with_name("master.key.new").exists()
        key, secret = await self._startup_secret(settings, clock)
        assert key == old and secret == SECRET_B

    # CancelledError is what Ctrl-C produces inside asyncio.run (KeyboardInterrupt itself would abort the
    # test runner); RuntimeError stands for a commit that raised after it became durable.
    @pytest.mark.parametrize("exc", [asyncio.CancelledError, RuntimeError])
    async def test_rotation_keeps_pending_key_if_commit_landed(
        self, data_dir, clock, monkeypatch, exc
    ) -> None:  # type: ignore[no-untyped-def]
        from keyladder.security.crypto import MasterKey
        from keyladder.services import key_rotation

        settings, rt = await self._setup(data_dir, clock)
        real = key_rotation.rewrap_all

        async def commit_then_die(*a, **k):  # type: ignore[no-untyped-def]
            await real(*a, **k)
            raise exc()

        monkeypatch.setattr(key_rotation, "rewrap_all", commit_then_die)
        new = MasterKey.generate()
        with pytest.raises(exc):
            await self._rotate(rt, settings, clock, new)
        await rt.close()
        assert settings.resolved_master_key_file.with_name("master.key.new").exists()
        key, secret = await self._startup_secret(settings, clock)
        assert key == new and secret == SECRET_B
        assert list(settings.data_dir.glob("master.key.bak-*"))

    async def test_crash_before_promotion_recovers(self, data_dir, clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from pathlib import Path

        from keyladder.security.crypto import MasterKey

        settings, rt = await self._setup(data_dir, clock)
        real_replace = Path.replace

        def no_promote(self, target):  # type: ignore[no-untyped-def]
            if self.name == "master.key.new":
                raise OSError("injected crash before promotion")
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", no_promote)
        new = MasterKey.generate()
        with pytest.raises(OSError):
            await self._rotate(rt, settings, clock, new)
        monkeypatch.setattr(Path, "replace", real_replace)
        await rt.close()
        key, secret = await self._startup_secret(settings, clock)
        assert key == new and secret == SECRET_B

    async def test_stale_pending_is_set_aside(self, data_dir, clock) -> None:  # type: ignore[no-untyped-def]
        from keyladder.security.crypto import MasterKey
        from keyladder.security.master_key import write_key_file

        settings, rt = await self._setup(data_dir, clock)
        await rt.close()
        write_key_file(settings.resolved_master_key_file.with_name("master.key.new"), MasterKey.generate())
        _key, secret = await self._startup_secret(settings, clock)
        assert secret == SECRET_B
        assert not settings.resolved_master_key_file.with_name("master.key.new").exists()
        assert list(settings.data_dir.glob("master.key.new.stale-*"))


# --------------------------------------------------------------------------- informational items


def test_info_azure_style_api_key_header_rejected(admin: Admin) -> None:
    response = admin.get("/admin/api/projects", headers={"api-key": "kl-whatever"})
    assert response.status_code == 401 and response.json()["error"]["code"] == "api_key_not_allowed"


def test_info_audit_details_checked_inside_lists() -> None:
    from keyladder.services.audit import _check_details

    with pytest.raises(ValueError, match="secret"):
        _check_details({"changes": [{"kind": "credential", "secret": "x"}]})


async def test_info_sql_parameters_hidden(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    from keyladder.db.engine import create_engine

    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'p.db'}")
    try:
        async with engine.connect() as conn:
            with pytest.raises(SQLAlchemyError) as info:
                await conn.execute(text("SELECT * FROM nope WHERE x = :v"), {"v": "sk-proj-PARAMSECRET123"})
        assert "PARAMSECRET" not in str(info.value)
    finally:
        await engine.dispose()
