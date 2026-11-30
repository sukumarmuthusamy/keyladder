"""Explicit upstream proxy (KEYLADDER_UPSTREAM_PROXY / _CA_BUNDLE)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from keyladder.providers import http as kl_http
from keyladder.providers.base import UpstreamError
from keyladder.providers.http import (
    EgressGuard,
    apply_upstream_settings,
    configure_upstream,
    default_egress_guard,
    make_http_client,
    upstream_network,
)
from tests.conftest import make_settings


@pytest.fixture(autouse=True)
def _reset_upstream() -> Iterator[None]:
    saved_net, saved_guard = kl_http._upstream, kl_http._default_guard
    yield
    kl_http._upstream, kl_http._default_guard = saved_net, saved_guard


def _unresolvable(_host: str, _port: int) -> list[str]:
    raise OSError("no DNS here")


def test_settings_default_off_and_reject_bad_urls(tmp_path: Path) -> None:
    s = make_settings(tmp_path)
    assert s.upstream_proxy is None and s.upstream_ca_bundle is None
    assert make_settings(tmp_path, upstream_proxy="").upstream_proxy is None
    with pytest.raises(ValidationError):
        make_settings(tmp_path, upstream_proxy="socks5://127.0.0.1:1080")
    with pytest.raises(ValidationError):
        make_settings(tmp_path, upstream_proxy="not a url")


async def test_without_proxy_the_client_has_no_proxy_mounts() -> None:
    async with make_http_client() as client:
        assert not client._mounts  # no proxy, no env trust
        assert client.trust_env is False


async def test_proxy_routes_providers_through_it_but_not_loopback() -> None:
    configure_upstream("http://proxy.example:3128", None)
    assert upstream_network().proxy == "http://proxy.example:3128"
    async with make_http_client() as client:
        patterns = {str(p.pattern) if hasattr(p, "pattern") else str(p) for p in client._mounts}
        assert any("localhost" in p for p in patterns)
        assert any("127.0.0.1" in p for p in patterns)
        provider = client._transport_for_url(client.build_request("GET", "https://api.groq.com/x").url)
        local = client._transport_for_url(client.build_request("GET", "http://127.0.0.1:11434/x").url)
        assert provider is not local
        assert provider._pool._proxy_url is not None  # type: ignore[attr-defined]
        assert getattr(local._pool, "_proxy_url", None) is None  # type: ignore[attr-defined]


async def test_unresolvable_public_host_allowed_only_in_proxy_mode() -> None:
    strict = EgressGuard(resolver=_unresolvable)
    with pytest.raises(UpstreamError):
        await strict.check("https://api.groq.com/openai/v1", allow_local=False)
    proxied = EgressGuard(resolver=_unresolvable, allow_unresolved=True)
    await proxied.check("https://api.groq.com/openai/v1", allow_local=False)


@pytest.mark.parametrize(
    "url",
    [
        "https://169.254.169.254/latest",
        "https://10.0.0.5/v1",
        "https://localhost/v1",
        "https://metadata.google.internal/v1",
        "http://api.groq.com/v1",
    ],
)
async def test_proxy_mode_still_refuses_local_and_metadata_targets(url: str) -> None:
    proxied = EgressGuard(resolver=_unresolvable, allow_unresolved=True)
    with pytest.raises(UpstreamError):
        await proxied.check(url, allow_local=False)


async def test_proxy_mode_still_checks_addresses_that_do_resolve() -> None:
    proxied = EgressGuard(resolver=lambda _h, _p: ["10.1.2.3"], allow_unresolved=True)
    with pytest.raises(UpstreamError):
        await proxied.check("https://evil.example.com/v1", allow_local=False)


def test_apply_settings_switches_default_guard_and_never_resets(tmp_path: Path) -> None:
    apply_upstream_settings(make_settings(tmp_path, upstream_proxy="http://proxy.example:3128"))
    assert upstream_network().proxy == "http://proxy.example:3128"
    assert default_egress_guard()._allow_unresolved is True
    # a throwaway app without a proxy (eval lab) must not switch a running server's proxy off
    apply_upstream_settings(make_settings(tmp_path))
    assert upstream_network().proxy == "http://proxy.example:3128"


async def test_ca_bundle_is_loaded(tmp_path: Path) -> None:
    import certifi

    configure_upstream(None, certifi.where())
    async with make_http_client() as client:
        assert client is not None  # a bad bundle path would raise while building the SSL context
    configure_upstream(None, str(tmp_path / "missing.pem"))
    with pytest.raises(OSError):
        make_http_client()


def test_rendered_provider_url_passes_dispatch_check_behind_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live finding: Cloudflare's rendered URL is owner-supplied (strict DNS check); behind the proxy the
    host does not resolve locally. Proxy mode accepts the unresolvable public name, nothing else."""
    from dataclasses import replace

    from keyladder.catalog import egress
    from keyladder.catalog.egress import EgressError
    from keyladder.catalog.registry import list_profiles
    from keyladder.services.snapshot import check_dispatch_url, resolve_provider

    def no_dns(_host: str, _port: int) -> list[str]:
        raise OSError("no DNS here")

    monkeypatch.setattr(egress, "default_resolver", no_dns)
    profiles = {p.slug: p for p in list_profiles()}
    cf = resolve_provider("cloudflare", None, profiles)
    assert cf is not None
    rendered = replace(
        cf,
        base_url="https://api.cloudflare.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1",
        missing_variables=(),
        owner_base_url=True,
    )
    with pytest.raises(EgressError) as info:
        check_dispatch_url(rendered)  # no proxy: unresolvable is refused (fail closed)
    assert info.value.reason == "unresolvable"
    configure_upstream("http://proxy.example:3128", None)
    check_dispatch_url(rendered)  # proxy mode: accepted
    for bad in ("https://10.0.0.1/v1", "https://localhost/v1", "https://169.254.169.254/v1"):
        with pytest.raises(EgressError):
            check_dispatch_url(replace(rendered, base_url=bad))
