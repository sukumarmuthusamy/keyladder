"""Container-local access: KEYLADDER_LOCAL_PEERS / KEYLADDER_CONTAINER_LOCAL."""

from __future__ import annotations

import ipaddress
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from keyladder.clock import FakeClock
from keyladder.security.local_peers import (
    LocalPeers,
    LocalPeersError,
    default_gateway,
    parse_network,
    resolve_local_peers,
)
from tests.conftest import OWNER, PASSWORD, SetupCapture, make_settings

GATEWAY = "172.30.87.1"
PORT_ORIGIN = "http://localhost:8787"
ROUTE_TABLE = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "eth0\t00000000\t01571EAC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
    "eth0\t00571EAC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
)


class TestParsing:
    @pytest.mark.parametrize(
        "bad",
        [
            "0.0.0.0/0",
            "172.16.0.0/12",
            "10.0.0.0/16",
            "172.17.0.0/23",
            "8.8.8.8/32",
            "169.254.169.254/32",
            "169.254.0.0/24",
            "224.0.0.1/32",
            "::/0",
            "fd00::/64",
            "2001:db8::1/128",
            "172.17.0.1/16",  # host bits set: ambiguous
            "not-an-ip",
        ],
    )
    def test_refuses_broad_public_or_odd(self, bad: str) -> None:
        with pytest.raises(LocalPeersError):
            parse_network(bad)

    @pytest.mark.parametrize(
        "good", ["172.30.87.1/32", "172.17.0.1", "192.168.65.0/24", "10.1.2.0/28", "fd00::1/128"]
    )
    def test_accepts_narrow_private(self, good: str) -> None:
        assert parse_network(good).prefixlen >= 24

    def test_contains(self) -> None:
        peers = LocalPeers((ipaddress.ip_network("172.30.87.1/32"),))
        assert peers.contains("172.30.87.1") and peers.contains("::ffff:172.30.87.1")
        assert (
            not peers.contains("172.30.87.2")
            and not peers.contains(None)
            and not peers.contains("testclient")
        )
        assert not LocalPeers.none().contains("172.30.87.1")

    def test_default_gateway_from_route_table(self, tmp_path: Path) -> None:
        route = tmp_path / "route"
        route.write_text(ROUTE_TABLE)
        assert str(default_gateway(route)) == GATEWAY
        assert resolve_local_peers([], True, route_file=route).describe() == f"{GATEWAY}/32"

    def test_container_local_fails_closed(self, tmp_path: Path) -> None:
        route = tmp_path / "route"
        route.write_text(ROUTE_TABLE.splitlines()[0] + "\n")
        with pytest.raises(LocalPeersError, match="no default gateway"):
            resolve_local_peers([], True, route_file=route)
        with pytest.raises(LocalPeersError, match="cannot read"):
            resolve_local_peers([], True, route_file=tmp_path / "missing")


class TestSettings:
    def test_off_by_default(self, tmp_path: Path) -> None:
        s = make_settings(tmp_path)
        assert s.local_peers == [] and s.container_local is False

    def test_csv_and_validation(self, tmp_path: Path) -> None:
        s = make_settings(tmp_path, local_peers="172.30.87.1/32, 192.168.65.0/24")
        assert s.local_peers == ["172.30.87.1/32", "192.168.65.0/24"]
        with pytest.raises(ValidationError, match="too broad"):
            make_settings(tmp_path, local_peers="0.0.0.0/0")

    def test_cannot_combine_with_trusted_proxies(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="cannot be combined"):
            make_settings(tmp_path, local_peers="172.30.87.1/32", trusted_proxies="10.0.0.5")
        with pytest.raises(ValidationError, match="cannot be combined"):
            make_settings(tmp_path, container_local=True, trusted_proxies="10.0.0.5")


def _container_app(data_dir: Path, clock: FakeClock, **overrides):  # type: ignore[no-untyped-def]
    from keyladder.app import create_app

    settings = make_settings(data_dir, host="0.0.0.0", allow_remote=True, **overrides)  # noqa: S104
    return create_app(settings, clock=clock)


def _setup(client: TestClient, token: str):  # type: ignore[no-untyped-def]
    return client.post(
        "/admin/api/setup",
        json={"token": token, "username": OWNER, "password": PASSWORD},
        headers={"origin": PORT_ORIGIN},
    )


class TestContainerAccess:
    def test_gateway_peer_signs_in_over_http_with_default_hosts(
        self, data_dir: Path, clock: FakeClock, setup_capture: SetupCapture
    ) -> None:
        app = _container_app(data_dir, clock, local_peers=f"{GATEWAY}/32")
        with TestClient(app, base_url=PORT_ORIGIN, client=(GATEWAY, 51000)) as browser:
            response = _setup(browser, setup_capture.token)
            assert response.status_code == 201, response.text
            cookie = response.headers["set-cookie"].lower()
            assert "secure" not in cookie and "httponly" in cookie and "samesite=strict" in cookie
            token = response.json()["csrf_token"]
            me = browser.get("/admin/api/me", headers={"x-csrf-token": token})
            assert me.status_code == 200
            mutation = browser.post(
                "/admin/api/projects",
                json={"slug": "p", "name": "P"},
                headers={"origin": PORT_ORIGIN, "x-csrf-token": token},
            )
            assert mutation.status_code == 201
            login = browser.post(
                "/admin/api/login",
                json={"username": OWNER, "password": PASSWORD},
                headers={"origin": PORT_ORIGIN},
            )
            assert login.status_code == 200
            # Same app via 127.0.0.1:8787 (the other default host) also works.
            other = TestClient(app, base_url="http://127.0.0.1:8787", client=(GATEWAY, 51001))
            login = other.post(
                "/admin/api/login",
                json={"username": OWNER, "password": PASSWORD},
                headers={"origin": "http://127.0.0.1:8787"},
            )
            assert login.status_code == 200

    def test_other_peers_still_need_tls(
        self, data_dir: Path, clock: FakeClock, setup_capture: SetupCapture
    ) -> None:
        app = _container_app(data_dir, clock, local_peers=f"{GATEWAY}/32")
        with TestClient(app, base_url=PORT_ORIGIN, client=("172.30.87.2", 51000)) as neighbour:
            refused = _setup(neighbour, setup_capture.token)
            assert refused.status_code == 400 and refused.json()["error"]["code"] == "tls_required"
            spoofed = neighbour.post(
                "/admin/api/setup",
                json={"token": setup_capture.token, "username": OWNER, "password": PASSWORD},
                headers={"origin": PORT_ORIGIN, "x-forwarded-for": GATEWAY, "x-real-ip": GATEWAY},
            )
            assert spoofed.status_code == 400  # forwarded headers never make a peer local

    def test_without_setting_gateway_is_refused(
        self, data_dir: Path, clock: FakeClock, setup_capture: SetupCapture
    ) -> None:
        app = _container_app(data_dir, clock)
        with TestClient(app, base_url=PORT_ORIGIN, client=(GATEWAY, 51000)) as browser:
            assert _setup(browser, setup_capture.token).json()["error"]["code"] == "tls_required"

    def test_container_local_uses_default_gateway_and_logs_notice(
        self,
        data_dir: Path,
        clock: FakeClock,
        setup_capture: SetupCapture,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from keyladder.security import local_peers

        route = tmp_path / "route"
        route.write_text(ROUTE_TABLE)
        monkeypatch.setattr(local_peers, "ROUTE_FILE", route)
        caplog.set_level(logging.WARNING, logger="keyladder.app")
        app = _container_app(data_dir, clock, container_local=True)
        with TestClient(app, base_url=PORT_ORIGIN, client=(GATEWAY, 51000)) as browser:
            assert _setup(browser, setup_capture.token).status_code == 201
        assert f"local peers enabled: {GATEWAY}/32" in caplog.text
        assert "published on host loopback" in caplog.text

    def test_container_local_without_gateway_refuses_to_start(
        self, data_dir: Path, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keyladder.security import local_peers

        monkeypatch.setattr(local_peers, "ROUTE_FILE", tmp_path / "missing")
        app = _container_app(data_dir, clock, container_local=True)
        with pytest.raises(LocalPeersError), TestClient(app, base_url=PORT_ORIGIN):
            pass


def test_serve_reports_bad_gateway_cleanly(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from keyladder.cli import app as cli_app
    from keyladder.security import local_peers

    route = tmp_path / "route"
    route.write_text(ROUTE_TABLE.replace("01571EAC", "010200C0"))  # 192.0.2.1: documentation range
    monkeypatch.setattr(local_peers, "ROUTE_FILE", route)
    for key, value in {
        "KEYLADDER_DATA_DIR": str(data_dir),
        "KEYLADDER_HOST": "0.0.0.0",  # noqa: S104
        "KEYLADDER_ALLOW_REMOTE": "true",
        "KEYLADDER_CONTAINER_LOCAL": "true",
    }.items():
        monkeypatch.setenv(key, value)
    result = CliRunner().invoke(cli_app, ["serve"])
    assert result.exit_code == 2
    assert "private LAN range" in result.output and "Traceback" not in result.output
