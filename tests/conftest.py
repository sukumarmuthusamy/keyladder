"""Shared fixtures.

* A network guard (installed for the whole session) fails any socket connection or DNS lookup that is not
  loopback/unix, so no test can reach the internet.
* Argon2 runs with cheap parameters in tests (production defaults are tested explicitly).
* ``settings``/``app``/``client`` give a fresh SQLite-backed app in a temp dir with a fake clock.
* ``pg_url`` is available when ``KEYLADDER_TEST_PG_URL`` points at a PostgreSQL database.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.testclient import TestClient

from keyladder.clock import FakeClock
from keyladder.security import passwords
from keyladder.settings import Settings

ORIGIN = "http://localhost"
OWNER = "owner"
PASSWORD = "correct horse battery staple"

# --------------------------------------------------------------------------- network guard


class NetworkBlockedError(RuntimeError):
    pass


_LOCAL_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "testserver", "mock"}


def _is_local_host(host: Any) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode()
    host = str(host).strip("[]").lower()
    if host in _LOCAL_NAMES or host == "":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _check(sock: socket.socket, address: Any) -> None:
    if sock.family == getattr(socket, "AF_UNIX", object()):
        return
    host = address[0] if isinstance(address, tuple) else address
    if not _is_local_host(host):
        raise NetworkBlockedError(f"tests must not open network connections (attempted {host!r})")


def _guarded_connect(self: socket.socket, address: Any) -> None:
    _check(self, address)
    _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    _check(self, address)
    return _real_connect_ex(self, address)


def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    if not _is_local_host(host):
        raise NetworkBlockedError(f"tests must not resolve external hostnames (attempted {host!r})")
    return _real_getaddrinfo(host, *args, **kwargs)


_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def pytest_configure(config: pytest.Config) -> None:
    # A loopback HTTP proxy would otherwise let clients tunnel to the internet past the socket guard.
    for var in _PROXY_VARS:
        os.environ.pop(var, None)
    os.environ["NO_PROXY"] = "*"
    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = _guarded_getaddrinfo


def pytest_unconfigure(config: pytest.Config) -> None:
    socket.socket.connect = _real_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _real_connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = _real_getaddrinfo


# --------------------------------------------------------------------------- environment hygiene


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in list(os.environ):
        if key.upper().startswith("KEYLADDER_") and key != "KEYLADDER_TEST_PG_URL":
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KEYLADDER_ENV_FILE", str(tmp_path / "no-such.env"))


@pytest.fixture(autouse=True)
def _fast_argon2() -> Iterator[None]:
    original = passwords.current_hasher()
    passwords.set_hasher(PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    yield
    passwords.set_hasher(original)


# --------------------------------------------------------------------------- app fixtures


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


def make_settings(data_dir: Path, **overrides: Any) -> Settings:
    return Settings(_env_file=None, data_dir=data_dir, **overrides)  # type: ignore[call-arg]


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    return make_settings(data_dir)


@dataclass
class SetupCapture:
    urls: list[str]

    @property
    def token(self) -> str:
        return self.urls[-1].split("token=", 1)[1]


@pytest.fixture
def setup_capture(monkeypatch: pytest.MonkeyPatch) -> SetupCapture:
    from keyladder.services import owner as owner_svc

    capture = SetupCapture([])
    original = owner_svc.announce_setup_url

    def record(url: str, purpose: str) -> None:
        capture.urls.append(url)
        original(url, purpose)

    monkeypatch.setattr(owner_svc, "announce_setup_url", record)
    return capture


@pytest.fixture
def app(settings: Settings, clock: FakeClock, setup_capture: SetupCapture) -> FastAPI:
    from keyladder.app import create_app

    return create_app(settings, clock=clock)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url=ORIGIN) as test_client:
        yield test_client


def do_setup(client: TestClient, token: str, *, username: str = OWNER, password: str = PASSWORD) -> Any:
    return client.post(
        "/admin/api/setup",
        json={"token": token, "username": username, "password": password},
        headers={"origin": ORIGIN},
    )


@dataclass
class Admin:
    """A signed-in test client: sends the request token on every request and Origin on mutations."""

    client: TestClient
    csrf: str

    def headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        return {"origin": ORIGIN, "x-csrf-token": self.csrf, **(extra or {})}

    def get(self, path: str, **kw: Any) -> Any:
        headers = {"x-csrf-token": self.csrf, **(kw.pop("headers", None) or {})}
        return self.client.get(path, headers=headers, **kw)

    def post(self, path: str, json: Any = None, **kw: Any) -> Any:
        return self.client.post(path, json=json, headers=self.headers(kw.pop("headers", None)), **kw)

    def put(self, path: str, json: Any = None, **kw: Any) -> Any:
        return self.client.put(path, json=json, headers=self.headers(kw.pop("headers", None)), **kw)

    def patch(self, path: str, json: Any = None, **kw: Any) -> Any:
        return self.client.patch(path, json=json, headers=self.headers(kw.pop("headers", None)), **kw)

    def delete(self, path: str, **kw: Any) -> Any:
        return self.client.delete(path, headers=self.headers(kw.pop("headers", None)), **kw)


@pytest.fixture
def admin(client: TestClient, setup_capture: SetupCapture) -> Admin:
    response = do_setup(client, setup_capture.token)
    assert response.status_code == 201, response.text
    return Admin(client, response.json()["csrf_token"])


# --------------------------------------------------------------------------- PostgreSQL (optional)


@pytest.fixture
def pg_url() -> str:
    url = os.environ.get("KEYLADDER_TEST_PG_URL")
    if not url:
        pytest.skip("set KEYLADDER_TEST_PG_URL to run PostgreSQL tests")
    return url


@pytest.fixture
async def pg_clean_url(pg_url: str) -> str:
    """``pg_url`` with every table dropped first (the database is reused across tests)."""
    from sqlalchemy import text

    from keyladder.db.engine import create_engine

    engine = create_engine(pg_url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()
    return pg_url
