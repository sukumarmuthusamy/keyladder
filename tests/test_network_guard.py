"""The test suite itself must never reach the network."""

from __future__ import annotations

import socket

import pytest

from tests.conftest import NetworkBlockedError


def test_external_connection_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock, pytest.raises(NetworkBlockedError):
        sock.connect(("93.184.216.34", 443))


def test_external_dns_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("example.com", 443)


def test_httpx_to_internet_blocked() -> None:
    import httpx

    with pytest.raises((NetworkBlockedError, httpx.ConnectError)):
        httpx.get("https://api.openai.com/v1/models", timeout=2)


def test_loopback_allowed() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=2):
            pass
