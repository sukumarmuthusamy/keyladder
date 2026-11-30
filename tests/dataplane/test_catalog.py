from __future__ import annotations

from pathlib import Path

import pytest

from keyladder.catalog.capabilities import Capability, CapabilityState, Lifecycle
from keyladder.catalog.egress import EgressError, render_base_url, validate_base_url
from keyladder.catalog.pricing import Pricing, cost_micro_usd, usd_to_micro
from keyladder.catalog.registry import (
    CatalogError,
    get_profile,
    list_profiles,
    load_model_catalog,
    load_model_catalog_from,
)
from keyladder.providers.registry import BUILTIN_ADAPTERS

REQUIRED = {
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "nvidia",
    "groq",
    "cerebras",
    "mistral",
    "deepseek",
    "together",
    "cohere",
    "huggingface",
    "sambanova",
    "cloudflare",
    "ollama",
    "custom_openai",
    "mock",
}


def test_profiles_present_and_honest() -> None:
    profiles = {p.slug: p for p in list_profiles()}
    assert set(profiles) == REQUIRED
    for p in profiles.values():
        assert p.adapter_type in BUILTIN_ADAPTERS
        assert p.verification.status == "documented_unverified" and p.verification.checked == "2026-11-26"
        if p.base_url and not p.is_local:
            assert p.base_url.startswith("https://")
    assert profiles["gemini"].base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert profiles["nvidia"].base_url == "https://integrate.api.nvidia.com/v1"
    assert profiles["ollama"].base_url == "http://127.0.0.1:11434/v1" and profiles["ollama"].is_local
    assert profiles["cloudflare"].base_url_variables == ("account_id",)
    assert profiles["openrouter"].quirks.optional_headers and not profiles["openrouter"].quirks.extra_headers
    assert get_profile("anthropic").adapter_type == "anthropic"
    with pytest.raises(KeyError):
        get_profile("nope")


def test_model_seed_claims_verified_only_with_a_live_probe_date() -> None:
    cat = load_model_catalog()
    assert cat.catalog_version and cat.checked_date == "2026-11-30"
    providers = {p.slug for p in list_profiles()}
    assert {m.provider_slug for m in cat.models} <= providers
    for m in cat.models:
        if CapabilityState.VERIFIED in m.capabilities.values():
            assert m.live_probe == "2026-11-30", f"{m.provider_slug}/{m.model_id}"
    verified = {
        (m.provider_slug, m.model_id)
        for m in cat.models
        if m.capabilities.get(Capability.CHAT) is CapabilityState.VERIFIED
    }
    assert ("groq", "openai/gpt-oss-120b") in verified and ("gemini", "gemini-3.5-flash") in verified
    gpt = cat.get("groq", "openai/gpt-oss-120b")
    assert gpt is not None and gpt.capabilities[Capability.JSON_SCHEMA] is CapabilityState.VERIFIED
    assert cat.get("gemini", "gemini-2.5-flash").lifecycle is Lifecycle.DEPRECATED  # type: ignore[union-attr]
    assert cat.get("gemini", "gemini-3.5-flash-lite").free_tier is True  # type: ignore[union-attr]
    assert all(m.pricing is None for m in cat.models if m.provider_slug != "mock")
    assert cat.get("mock", "mock-tools") is not None and len(cat.for_provider("mock")) >= 15


def test_loader_rejects_verified_and_unknown_keys(tmp_path: Path) -> None:
    f = tmp_path / "m.yaml"
    f.write_text(
        'catalog_version: "x"\nchecked_date: "d"\nmodels:\n  - {provider: mock, model_id: a, display_name: a, source: synthetic, capabilities: {chat: verified}}\n'  # noqa: E501
    )
    with pytest.raises(CatalogError):
        load_model_catalog_from(f)
    f.write_text(
        'catalog_version: "x"\nchecked_date: "d"\nmodels:\n  - {provider: mock, model_id: a, display_name: a, source: synthetic, live_probe: "2026-11-30", capabilities: {chat: verified}}\n'  # noqa: E501
    )
    assert load_model_catalog_from(f).models[0].live_probe == "2026-11-30"
    f.write_text(
        'catalog_version: "x"\nchecked_date: "d"\nmodels:\n  - {provider: mock, model_id: a, display_name: a, source: synthetic, typo: 1}\n'  # noqa: E501
    )
    with pytest.raises(ValueError):
        load_model_catalog_from(f)


def test_pricing_integer_math() -> None:
    assert usd_to_micro("0.15") == 150_000 and usd_to_micro(0.1) == 100_000
    p = Pricing.from_usd_per_mtok("0.15", "0.60")
    assert cost_micro_usd(p, 1_000_000, 0) == 150_000
    assert cost_micro_usd(p, 1, 0) == 1  # rounds up
    assert cost_micro_usd(Pricing(0, 0), 10**9, 10**9) == 0
    with pytest.raises(ValueError):
        Pricing(-1, 0)


def public(host: str, port: int) -> list[str]:
    return ["93.184.215.14"]


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://x.com", "scheme_not_allowed"),
        ("http://api.example.com/v1", "https_required"),
        ("https://user:pw@api.example.com", "userinfo_not_allowed"),
        ("https://api.example.com/v1?x=1", "query_not_allowed"),
        ("https://api.example.com/v1#f", "query_not_allowed"),
        ("https://127.0.0.1/v1", "private_address"),
        ("https://10.1.2.3", "private_address"),
        ("https://[::1]/", "private_address"),
        ("https://100.64.1.1", "private_address"),
        ("https://169.254.169.254/latest", "metadata_address"),
        ("https://[fd00:ec2::254]/", "metadata_address"),
        ("https://[::ffff:169.254.169.254]/", "metadata_address"),
        ("https://169.254.1.1", "forbidden_address"),
        ("https://0.0.0.0", "forbidden_address"),
        ("https://224.0.0.1", "forbidden_address"),
        ("https://2130706433/", "ambiguous_host"),
        ("https://0x7f.1/", "ambiguous_host"),
        ("https://017.0.0.1/", "ambiguous_host"),
        ("https://localhost:8080", "private_address"),
        ("https://svc.internal", "private_address"),
        ("https://metadata.google.internal/", "metadata_address"),
        ("https://exa mple.com", "invalid_url"),
        ("https://bad_host!.com", "invalid_host"),
        ("https://api.example.com:99999", "invalid_url"),
    ],
)
def test_egress_rejections(url: str, reason: str) -> None:
    with pytest.raises(EgressError) as ei:
        validate_base_url(url, allow_local=False, resolver=public)
    assert ei.value.reason == reason


def test_egress_dns_and_local() -> None:
    ok = validate_base_url("https://api.example.com/v1", allow_local=False, resolver=public)
    assert (
        ok.host == "api.example.com"
        and ok.port == 443
        and not ok.is_local
        and ok.resolved == ("93.184.215.14",)
    )
    with pytest.raises(EgressError) as ei:
        validate_base_url(
            "https://rebind.example.com",
            allow_local=False,
            resolver=lambda h, p: ["93.184.215.14", "10.0.0.5"],
        )
    assert ei.value.reason == "private_address"
    with pytest.raises(EgressError) as ei:
        validate_base_url(
            "https://x.example.com", allow_local=True, resolver=lambda h, p: ["169.254.169.254"]
        )
    assert ei.value.reason == "metadata_address"  # never allowed, even for local endpoints

    def boom(h: str, p: int) -> list[str]:
        raise OSError("nxdomain")

    with pytest.raises(EgressError) as ei:
        validate_base_url("https://nx.example.com", allow_local=False, resolver=boom)
    assert ei.value.reason == "unresolvable"
    local = validate_base_url("http://127.0.0.1:11434/v1", allow_local=True)
    assert local.is_local and local.scheme == "http"
    lan = validate_base_url(
        "http://ollama.local:11434/v1", allow_local=True, resolver=lambda h, p: ["192.168.1.9"]
    )
    assert lan.is_local
    assert validate_base_url("https://api.example.com", allow_local=False, resolve=False).resolved == ()


def test_render_base_url() -> None:
    t = get_profile("cloudflare").base_url
    assert (
        render_base_url(t, {"account_id": "abc123"})
        == "https://api.cloudflare.com/client/v4/accounts/abc123/ai/v1"
    )
    for bad in ("evil.com/x", "../..", "a@b", ""):
        with pytest.raises(EgressError):
            render_base_url(t, {"account_id": bad})
    with pytest.raises(EgressError):
        render_base_url(t, {})
