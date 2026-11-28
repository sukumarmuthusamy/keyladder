"""Fixtures for data-plane tests (no network: httpx.MockTransport / ASGITransport only)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest

from keyladder.mock_upstream.server import MockConfig, create_app


@pytest.fixture
def mock_app():  # type: ignore[no-untyped-def]
    return create_app(MockConfig(slow_ms=10, timeout_ms=50))


@pytest.fixture
async def mock_client(mock_app) -> AsyncIterator[httpx.AsyncClient]:  # type: ignore[no-untyped-def]
    transport = httpx.ASGITransport(app=mock_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        yield client


#: Fake DNS for the connect-time egress guard (no real resolution in tests).
FAKE_DNS = {"upstream.test": ["93.184.215.14"], "mock": ["127.0.0.1"]}


def fake_resolver(host: str, port: int) -> list[str]:
    return FAKE_DNS.get(host, ["93.184.215.14"])


@pytest.fixture(autouse=True)
def _egress_guard_with_fake_dns():  # type: ignore[no-untyped-def]
    from keyladder.providers import http as kl_http

    previous = kl_http.default_egress_guard()
    kl_http.set_default_egress_guard(kl_http.EgressGuard(resolver=fake_resolver, cache_ttl_s=0))
    yield
    kl_http.set_default_egress_guard(previous)
