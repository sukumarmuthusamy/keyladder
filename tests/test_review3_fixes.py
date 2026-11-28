"""Regression tests for a backend security review: login-throttle eviction (N1), ``settings.base_url``
overrides (N4), demo-data removal (N7), NAT64/embedded-IPv4 egress (N8), route-table parsing (N9), driver
SQL logging (I1), ``/index.html`` headers (I2) and ``/openapi.json`` access (I3)."""

from __future__ import annotations

from datetime import timedelta

from keyladder.clock import FakeClock
from keyladder.security.throttle import FULL_TABLE_WAIT, LoginThrottle, ip_key

# --------------------------------------------------------------------------- N1


class TestN1ThrottleEviction:
    def test_flood_cannot_evict_blocked_owner_entry(self, clock: FakeClock) -> None:
        """Ported repro (test_fverify.py::test_f1_eviction_resets_owner_counter)."""
        t = LoginThrottle(clock)
        for i in range(16):
            clock.advance(t.retry_after("owner", f"2001:db8::{i}") + 0.001)
            assert t.begin("owner", f"2001:db8::{i}") == 0
        assert t.retry_after("owner", "2001:db8:1::1") >= 899
        for n in range(20000):
            clock.advance(0.001)
            t.begin(f"junk{n}", f"2001:db8:2::{n:x}")
        assert t.retry_after("owner", "2001:db8:1::1") > 0

    def test_flood_from_distinct_prefixes_cannot_evict_block(self, clock: FakeClock) -> None:
        t = LoginThrottle(clock, max_entries=200)
        for _ in range(6):
            t.record_failure("owner", "198.51.100.7")
        assert t.retry_after("owner", None) > 0
        for n in range(5000):
            t.begin(f"junk{n}", f"2001:db8:{n:x}::1")  # a fresh /64 every time
        assert t.retry_after("owner", None) > 0
        assert len(t._entries) <= 200

    def test_full_table_of_blocks_fails_closed_for_new_remote_keys(self, clock: FakeClock) -> None:
        t = LoginThrottle(clock, max_entries=20, free_attempts=1)
        for n in range(10):
            t.record_failure(f"u{n}", f"198.51.100.{n}")  # 20 blocked entries (user + ip each)
        assert len(t._entries) == 20
        assert t.begin("newcomer", "203.0.113.9") == FULL_TABLE_WAIT
        assert len(t._entries) == 20 and all(e.blocked_until for e in t._entries.values())
        # The owner on the machine itself still gets attempts (bounded loopback reserve).
        assert t.begin("owner", "127.0.0.1") == 0
        assert t.begin("owner", "::1") > 0  # same loopback key and username: now throttled normally

    def test_ipv6_keyed_by_64(self) -> None:
        assert ip_key("2001:db8:1:2::1") == ip_key("2001:db8:1:2:ffff::9") == "ip6:2001:db8:1:2::/64"
        assert ip_key("2001:db8:1:3::1") != ip_key("2001:db8:1:2::1")
        assert ip_key("::ffff:198.51.100.7") == ip_key("198.51.100.7") == "ip:198.51.100.7"
        assert ip_key("127.0.0.5") == ip_key("::1") == "ip:loopback"
        assert ip_key("testclient") == "ip:testclient" and ip_key(None) is None

    def test_one_prefix_shares_a_counter(self, clock: FakeClock) -> None:
        t = LoginThrottle(clock)
        for n in range(5):
            assert t.begin(f"x{n}", f"2001:db8:7:7::{n + 1}") == 0
        assert t.begin("other", "2001:db8:7:7::99") > 0
        clock.advance(timedelta(hours=2))
        assert t.begin("other", "2001:db8:7:7::99") == 0


# --------------------------------------------------------------------------- N4

from tests.conftest import Admin  # noqa: E402


def _providers(admin: Admin) -> dict[str, dict]:  # type: ignore[type-arg]
    return {p["slug"]: p for p in admin.get("/admin/api/providers").json()["items"]}


class TestN4SettingsBaseUrl:
    def test_import_settings_base_url_on_builtin_is_validated(self, admin: Admin) -> None:
        """Ported repro (test_fverify.py::test_f2_settings_base_url_on_builtin)."""
        doc = (
            "version: 1\nproviders:\n  - slug: custom_openai\n    settings:\n      base_url: http://169.254.169.254/latest\n"
            "  - slug: ollama\n    settings:\n      base_url: http://169.254.169.254/latest\n"
        )
        response = admin.post("/admin/api/config/import", json={"yaml": doc, "dry_run": False})
        assert response.status_code == 400, response.text
        assert "settings.base_url" in response.json()["error"]["message"]
        export = admin.get("/admin/api/config/export").text
        assert "169.254" not in export

    def test_patch_settings_base_url_is_validated(self, admin: Admin) -> None:
        for slug, url in [
            ("custom_openai", "http://169.254.169.254/latest"),
            ("custom_openai", "http://192.168.1.5:8000/v1"),  # not local: https and public required
            ("custom_openai", "https://2130706433/v1"),
            ("ollama", "http://[fd00:ec2::254]/"),
            ("mock", "http://metadata.google.internal/"),
        ]:
            response = admin.patch(f"/admin/api/providers/{slug}", json={"settings": {"base_url": url}})
            assert response.status_code == 400, (slug, url, response.text)

    def test_override_only_on_overridable_builtins(self, admin: Admin) -> None:
        refused = admin.patch(
            "/admin/api/providers/openai", json={"settings": {"base_url": "https://x.example/v1"}}
        )
        assert refused.status_code == 400 and "does not allow" in refused.json()["error"]["message"]
        custom = admin.post(
            "/admin/api/providers/custom",
            json={"slug": "mine", "display_name": "Mine", "base_url": "https://llm.example.com/v1"},
        )
        assert custom.status_code == 201
        assert (
            admin.patch(
                "/admin/api/providers/mine", json={"settings": {"base_url": "https://a.example"}}
            ).status_code
            == 400
        )

    def test_effective_url_in_listing_and_plan(self, admin: Admin) -> None:
        before = _providers(admin)["ollama"]
        assert before["effective_base_url"] == before["base_url"]
        doc = "providers:\n  - slug: ollama\n    settings:\n      base_url: http://192.168.1.20:11434/v1/\n"
        dry = admin.post("/admin/api/config/import", json={"yaml": doc, "dry_run": True}).json()
        change = next(c for c in dry["changes"] if c["kind"] == "provider")
        assert change["effective_base_url"] == "http://192.168.1.20:11434/v1"
        assert "effective_base_url" in change["fields"]
        admin.post("/admin/api/config/import", json={"yaml": doc, "dry_run": False})
        after = _providers(admin)["ollama"]
        assert after["effective_base_url"] == "http://192.168.1.20:11434/v1" and after["anomaly"] is None
        cleared = admin.patch("/admin/api/providers/ollama", json={"settings": {}}).json()
        assert cleared["effective_base_url"] == before["base_url"]

    def test_legacy_unvalidated_override_is_flagged(self, admin: Admin, app) -> None:  # type: ignore[no-untyped-def]
        from keyladder.db.models import ProviderConfig
        from keyladder.db.tx import write_tx
        from keyladder.ids import new_ulid
        from tests.helpers import run_db

        async def inject(maker) -> None:  # type: ignore[no-untyped-def]
            async with maker() as db, write_tx(db):
                now = app.state.ctx.clock.now()
                db.add(
                    ProviderConfig(
                        id=new_ulid(),
                        provider_slug="custom_openai",
                        is_custom=False,
                        enabled=True,
                        is_local=False,
                        settings={"base_url": "http://169.254.169.254/latest"},
                        created_at=now,
                        updated_at=now,
                    )
                )

        run_db(app.state.ctx.settings, inject)
        listed = _providers(admin)["custom_openai"]
        assert listed["anomaly"] and "fails validation" in listed["anomaly"]


# --------------------------------------------------------------------------- N7


async def _demo_runtime(settings, clock):  # type: ignore[no-untyped-def]
    """Runtime with the catalog synced, as the server does before seeding the demo."""
    from keyladder.db.tx import write_tx
    from keyladder.runtime import open_runtime
    from keyladder.services.catalog_sync import sync_catalog

    rt = await open_runtime(settings, clock)
    async with rt.sessionmaker() as db, write_tx(db):
        await sync_catalog(db, clock=clock)
    return rt


async def _limit_names(maker) -> list[str]:  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    from keyladder.db.models import Limit

    async with maker() as db:
        return sorted((await db.execute(select(Limit.name))).scalars())


class TestN7DemoRemoval:
    async def test_owner_objects_with_demo_like_names_survive(self, settings, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
        from keyladder.db.tx import write_tx
        from keyladder.services.audit import CLI
        from keyladder.services.config_io import apply_document, parse_document
        from keyladder.services.demo import remove_demo, seed_demo

        rt = await _demo_runtime(settings, clock)
        try:
            async with rt.sessionmaker() as db, write_tx(db):
                await seed_demo(db, master=rt.master_key, clock=clock, port=8787, actor=CLI)
            owner_doc = parse_document(
                "projects:\n- {slug: app, name: App}\n"
                "limits:\n"
                "- {name: demo-prod-budget, scope_type: project, scope: app, metric: requests,"
                " window_kind: day, cap: 5}\n"
                "- {name: DEMO-owner-cap, scope_type: gateway, metric: requests, window_kind: day, cap: 7}\n"
            )
            async with rt.sessionmaker() as db, write_tx(db):
                await apply_document(db, owner_doc, master=rt.master_key, clock=clock, actor=CLI)
            assert "DEMO-pool-daily" in await _limit_names(rt.sessionmaker)
            async with rt.sessionmaker() as db, write_tx(db):
                counts = await remove_demo(db, clock=clock, actor=CLI)
            assert counts["limits"] == 3 and counts["projects"] == 1
            assert await _limit_names(rt.sessionmaker) == ["DEMO-owner-cap", "demo-prod-budget"]
            # Idempotent: a second removal deletes nothing.
            async with rt.sessionmaker() as db, write_tx(db):
                again = await remove_demo(db, clock=clock, actor=CLI)
            assert sum(again.values()) == 0
        finally:
            await rt.close()

    async def test_reseed_does_not_adopt_owner_object_with_demo_name(
        self, settings, clock: FakeClock
    ) -> None:  # type: ignore[no-untyped-def]
        """An owner object that pre-exists under a demo natural key is updated by the seed but never
        recorded, so removal leaves it alone."""
        from keyladder.db.tx import write_tx
        from keyladder.services.audit import CLI
        from keyladder.services.config_io import apply_document, parse_document
        from keyladder.services.demo import remove_demo, seed_demo

        rt = await _demo_runtime(settings, clock)
        try:
            owner_doc = parse_document(
                "limits:\n- {name: DEMO-project-minute, scope_type: gateway, metric: requests,"
                " window_kind: day, cap: 9, description: mine}\n"
            )
            async with rt.sessionmaker() as db, write_tx(db):
                await apply_document(db, owner_doc, master=rt.master_key, clock=clock, actor=CLI)
                await seed_demo(db, master=rt.master_key, clock=clock, port=8787, actor=CLI)
            async with rt.sessionmaker() as db, write_tx(db):
                await remove_demo(db, clock=clock, actor=CLI)
            assert await _limit_names(rt.sessionmaker) == ["DEMO-project-minute"]
        finally:
            await rt.close()

    def test_api_removal_records_names(self, admin: Admin, settings, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
        """Ported repro (test_demo_and_pg_overflow.py::test_demo_removal_deletes_owner_limit)."""
        project = admin.post("/admin/api/projects", json={"slug": "app", "name": "App"}).json()
        admin.post(
            "/admin/api/limits",
            json={
                "name": "demo-prod-budget",
                "scope_type": "project",
                "scope_id": project["id"],
                "metric": "requests",
                "window_kind": "day",
                "cap": 5,
            },
        )
        response = admin.delete("/admin/api/demo")
        assert response.status_code == 200, response.text
        names = [x["name"] for x in admin.get("/admin/api/limits").json()["items"]]
        assert names == ["demo-prod-budget"]


# --------------------------------------------------------------------------- N8

import pytest  # noqa: E402

N8_REFUSED = [
    "https://[64:ff9b::a9fe:a9fe]/v1",  # NAT64 -> 169.254.169.254 (metadata)
    "https://[64:ff9b::7f00:1]/v1",  # NAT64 -> 127.0.0.1
    "https://[64:ff9b::c0a8:101]/v1",  # NAT64 -> 192.168.1.1
    "https://[64:ff9b:1::808:808]/v1",  # local-use NAT64: embedding not knowable
    "https://[::7f00:1]/v1",  # IPv4-compatible
    "https://[::808:808]/v1",  # IPv4-compatible (deprecated form, even if public)
    "https://[::ffff:0:a9fe:a9fe]/v1",  # IPv4-translated -> metadata
]


class TestN8EmbeddedIPv4:
    @pytest.mark.parametrize("url", N8_REFUSED)
    def test_validator_refuses(self, url: str) -> None:
        from keyladder.catalog.egress import EgressError, validate_base_url

        for allow_local in (False, True):
            with pytest.raises(EgressError):
                validate_base_url(url, allow_local=allow_local, resolve=False)

    def test_public_embedded_address_still_allowed(self) -> None:
        from keyladder.catalog.egress import validate_base_url

        assert validate_base_url("https://[64:ff9b::808:808]/v1", allow_local=False, resolve=False)
        assert validate_base_url("http://[::1]:11434/v1", allow_local=True, resolve=False)

    @pytest.mark.parametrize("addr", ["64:ff9b::a9fe:a9fe", "64:ff9b::7f00:1", "::ffff:0:a00:1", "::7f00:1"])
    async def test_connect_time_guard_refuses_resolved_nat64(self, addr: str) -> None:
        from keyladder.providers.base import UpstreamError
        from keyladder.providers.http import EgressGuard

        guard = EgressGuard(resolver=lambda _h, _p: [addr])
        with pytest.raises(UpstreamError):
            await guard.check("https://api.example.com/v1", allow_local=False)

    def test_custom_provider_api_refuses(self, admin: Admin) -> None:
        for i, url in enumerate(N8_REFUSED):
            body = {"slug": f"nat{i}", "display_name": "x", "base_url": url, "is_local": False}
            assert admin.post("/admin/api/providers/custom", json=body).status_code == 400, url


# --------------------------------------------------------------------------- N9

from pathlib import Path  # noqa: E402

ROUTE_HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"


def _route(tmp_path: Path, *rows: str) -> Path:
    path = tmp_path / "route"
    path.write_text(ROUTE_HEADER + "".join(r + "\n" for r in rows))
    return path


def _row(dest: str, gw: str, flags: str, metric: int, mask: str) -> str:
    return f"eth0\t{dest}\t{gw}\t{flags}\t0\t0\t{metric}\t{mask}\t0\t0\t0"


class TestN9RouteParsing:
    def test_vpn_split_route_is_not_the_default(self, tmp_path: Path) -> None:
        from keyladder.security.local_peers import default_gateway

        route = _route(
            tmp_path,
            _row("00000000", "0101A8C0", "0003", 0, "00000080"),  # 0.0.0.0/1 via 192.168.1.1 (VPN split)
            _row("00000080", "0101A8C0", "0003", 0, "00000080"),  # 128.0.0.0/1
            _row("00000000", "01571EAC", "0003", 100, "00000000"),  # real default via 172.30.87.1
        )
        assert str(default_gateway(route)) == "172.30.87.1"

    def test_requires_up_and_gateway_flags_and_prefers_lowest_metric(self, tmp_path: Path) -> None:
        from keyladder.security.local_peers import default_gateway

        route = _route(
            tmp_path,
            _row("00000000", "0A0A0A0A", "0002", 0, "00000000"),  # not RTF_UP
            _row("00000000", "02571EAC", "0003", 600, "00000000"),
            _row("00000000", "01571EAC", "0003", 50, "00000000"),
        )
        assert str(default_gateway(route)) == "172.30.87.1"

    @pytest.mark.parametrize(
        "row",
        [
            _row("00000000", "01571EAC", "zz", 0, "00000000"),  # bad flags
            _row("00000000", "NOTHEX!!", "0003", 0, "00000000"),
            _row("00000000", "01571EAC", "0003", -1, "00000000").replace("-1", "x"),
            "eth0\t00000000",  # truncated
        ],
    )
    def test_malformed_input_is_a_clean_error(self, tmp_path: Path, row: str) -> None:
        from keyladder.security.local_peers import LocalPeersError, default_gateway

        with pytest.raises(LocalPeersError):
            default_gateway(_route(tmp_path, row))

    def test_bad_header_and_binary(self, tmp_path: Path) -> None:
        from keyladder.security.local_peers import LocalPeersError, default_gateway

        bad = tmp_path / "bad"
        bad.write_text("garbage\n1 2 3\n")
        with pytest.raises(LocalPeersError):
            default_gateway(bad)
        binary = tmp_path / "bin"
        binary.write_bytes(b"\xff\xfe\x00")
        with pytest.raises(LocalPeersError):
            default_gateway(binary)


# --------------------------------------------------------------------------- I1


class TestI1NoSqlParameterLogging:
    def test_debug_level_does_not_log_sql_parameters(self, tmp_path: Path, clock: FakeClock) -> None:
        """At KEYLADDER_LOG_LEVEL=DEBUG nothing a driver logs about statements reaches the output."""
        import asyncio
        import io
        import logging

        from keyladder.observability.logging import configure_logging
        from keyladder.runtime import open_runtime
        from tests.conftest import make_settings
        from tests.helpers import add_credential

        root = logging.getLogger()
        saved_level, saved_handlers = root.level, list(root.handlers)
        configure_logging("DEBUG")
        stream = io.StringIO()
        ours = next(h for h in root.handlers if h.get_name() == "keyladder")
        ours.setStream(stream)  # type: ignore[attr-defined]
        try:

            async def go() -> None:
                rt = await open_runtime(make_settings(tmp_path / "d"), clock)
                try:
                    await add_credential(
                        rt.sessionmaker, rt.master_key, clock, secret="sk-proj-I1SECRETVALUE0123"
                    )
                finally:
                    await rt.close()

            asyncio.run(go())
        finally:
            for handler in list(root.handlers):
                if handler not in saved_handlers:
                    root.removeHandler(handler)
            root.setLevel(saved_level)
        output = stream.getvalue()
        assert "executing" not in output and "INSERT INTO" not in output and "$argon2" not in output
        for name in ("aiosqlite", "asyncpg", "sqlalchemy"):
            assert logging.getLogger(name).level == logging.WARNING

    def test_filter_drops_driver_records_even_if_level_lowered(self) -> None:
        import io
        import logging

        from keyladder.security.redaction import RedactingFilter

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter())
        logger = logging.getLogger("aiosqlite")
        old_level, old_prop = logger.level, logger.propagate
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            logger.debug(
                "executing functools.partial(<built-in method execute>, 'INSERT', ('hash', 'digest'))"
            )
            logger.warning("connection problem")
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
            logger.propagate = old_prop
        assert "executing" not in stream.getvalue() and "connection problem" in stream.getvalue()


# --------------------------------------------------------------------------- I2


class TestI2IndexHtml:
    def test_index_html_gets_nonce_and_no_store(
        self, tmp_path: Path, settings, clock: FakeClock, setup_capture
    ) -> None:  # type: ignore[no-untyped-def]
        from fastapi.testclient import TestClient

        from keyladder.app import create_app
        from tests.conftest import ORIGIN

        static = tmp_path / "static"
        (static / "assets").mkdir(parents=True)
        (static / "index.html").write_text(
            "<!doctype html><html><head><title>x</title></head><body></body></html>"
        )
        (static / "assets" / "app.js").write_text("1")
        with TestClient(create_app(settings, clock=clock, static_dir=static), base_url=ORIGIN) as client:
            for path in ("/index.html", "/assets/../index.html", "/", "/projects"):
                response = client.get(path)
                assert response.status_code == 200, path
                assert '<meta name="csp-nonce"' in response.text, path
                assert response.headers["cache-control"] == "no-store", path
                assert "'nonce-" in response.headers["content-security-policy"], path
            asset = client.get("/assets/app.js")
            assert "immutable" in asset.headers["cache-control"]


# --------------------------------------------------------------------------- I3


class TestI3OpenApi:
    def test_openapi_requires_owner_session(self, admin: Admin, app) -> None:  # type: ignore[no-untyped-def]
        from fastapi.testclient import TestClient

        from tests.conftest import ORIGIN

        anonymous = TestClient(app, base_url=ORIGIN)
        assert anonymous.get("/openapi.json").status_code == 401
        for path in ("/docs", "/redoc"):  # no API docs UI; the SPA fallback may answer with the dashboard
            body = anonymous.get(path).text.lower()
            assert "swagger" not in body and "redoc" not in body and "openapi" not in body, path
        schema = admin.get("/openapi.json")
        assert schema.status_code == 200 and "/admin/api/projects" in schema.json()["paths"]

    def test_schema_export_still_works(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """scripts/export_openapi.py builds the schema in-process; gating the route must not affect it."""
        import importlib.util
        import json
        import sys

        root = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location(
            "export_openapi", root / "scripts" / "export_openapi.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        out = tmp_path / "openapi.json"
        monkeypatch.setattr(sys, "argv", ["export_openapi.py", str(out)])
        assert module.main() == 0
        assert "/admin/api/projects" in json.loads(out.read_text())["paths"]
