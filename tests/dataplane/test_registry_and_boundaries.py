from __future__ import annotations

import ast
from importlib.metadata import EntryPoint
from pathlib import Path

import httpx
import pytest

import keyladder
from keyladder.catalog.registry import get_profile
from keyladder.providers.anthropic import AnthropicAdapter
from keyladder.providers.base import ProviderAdapter
from keyladder.providers.openai_compat import OpenAICompatAdapter
from keyladder.providers.registry import AdapterRegistry, UnknownAdapterType, default_registry

PKG = Path(keyladder.__file__).parent
OWNED = ["protocol", "providers", "catalog", "routing", "mock_upstream"]
FORBIDDEN = ("keyladder.db", "keyladder.api", "keyladder.quota")


def test_builtin_adapters_satisfy_protocol() -> None:
    reg = default_registry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    assert isinstance(reg.create(get_profile("openai"), client), OpenAICompatAdapter)
    assert isinstance(reg.create(get_profile("anthropic"), client), AnthropicAdapter)
    assert isinstance(reg.create(get_profile("mock"), client), ProviderAdapter)
    with pytest.raises(UnknownAdapterType):
        from dataclasses import replace

        reg.create(replace(get_profile("openai"), adapter_type="nope"), client)


def fake_ep(name: str, value: str) -> EntryPoint:
    return EntryPoint(name=name, value=value, group="keyladder.providers")


def test_plugins_only_when_enabled_and_never_override_builtins() -> None:
    eps = [
        fake_ep("echo_plugin", "keyladder.providers.openai_compat:OpenAICompatAdapter"),
        fake_ep("openai_compat", "builtins:print"),
        fake_ep("broken", "no_such_module_xyz:thing"),
        fake_ep("not_callable", "keyladder.providers.registry:ENTRY_POINT_GROUP"),
        fake_ep("denied", "keyladder.providers.openai_compat:OpenAICompatAdapter"),
    ]
    reg = AdapterRegistry()
    assert reg.load_plugins(enable_plugins=False, discovered=eps).loaded == []
    assert "echo_plugin" not in reg.adapter_types
    rep = reg.load_plugins(
        enable_plugins=True,
        discovered=eps,
        allowed=frozenset({"echo_plugin", "openai_compat", "broken", "not_callable"}),
    )
    assert rep.loaded == ["echo_plugin"]
    reasons = dict(rep.skipped)
    assert "collides" in reasons["openai_compat"] and "failed to load" in reasons["broken"]
    assert "not callable" in reasons["not_callable"] and "allowlist" in reasons["denied"]
    assert reg.is_plugin("echo_plugin") and not reg.is_plugin("openai_compat")


@pytest.mark.parametrize("pkg", OWNED)
def test_import_boundaries(pkg: str) -> None:
    for path in (PKG / pkg).rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                assert not n.startswith(FORBIDDEN), f"{path} imports {n}"


def test_no_follow_redirects_true_anywhere() -> None:
    for pkg in ("providers",):
        for path in (PKG / pkg).rglob("*.py"):
            assert "follow_redirects=True" not in path.read_text(encoding="utf-8")


async def test_example_plugin_conforms(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from .helpers import areq, chat_req

    monkeypatch.syspath_prepend(str(PKG.parent.parent / "examples" / "provider_plugin" / "src"))
    ep = fake_ep("example_echo", "keyladder_example_echo:EchoAdapter")
    reg = AdapterRegistry()
    assert reg.load_plugins(enable_plugins=True, discovered=[ep]).loaded == ["example_echo"]
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    ad = reg.create(replace(get_profile("custom_openai"), adapter_type="example_echo"), client)
    res = await ad.chat(areq(chat_req()))
    assert res.response.choices[0].message.content == "echo: hello"
    async with ad.chat_stream(areq(chat_req(stream=True))) as s:
        chunks = [c async for c in s]
    assert chunks[-1].choices[0].finish_reason == "stop" and s.summary is not None
    assert (await ad.check_credential(secret=None, base_url="")).ok


def test_l11_systemexit_in_plugin_import_does_not_crash_and_qualified_allowlist(
    tmp_path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / "kl_exit_plugin.py").write_text("raise SystemExit(3)\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    reg = AdapterRegistry()
    rep = reg.load_plugins(enable_plugins=True, discovered=[fake_ep("exiter", "kl_exit_plugin:x")])
    assert rep.loaded == [] and "SystemExit" in dict(rep.skipped)["exiter"]
    # qualified allowlist entries require the providing distribution to match (fake EPs have none)
    ep = fake_ep("echo_plugin", "keyladder.providers.openai_compat:OpenAICompatAdapter")
    rep2 = AdapterRegistry().load_plugins(
        enable_plugins=True, discovered=[ep], allowed=frozenset({"trusted-dist:echo_plugin"})
    )
    assert rep2.loaded == [] and "allowlist" in dict(rep2.skipped)["echo_plugin"]
