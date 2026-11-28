"""Adapter registry and third-party plugin loader.

Built-in adapter types: ``openai_compat``, ``anthropic`` and ``mock`` (the mock is the OpenAI-compatible
adapter pointed at the bundled mock upstream).

Third-party adapters are discovered through the ``keyladder.providers`` entry-point group, **only** when
the owner enables plugins (settings flag passed in as ``enable_plugins``), optionally restricted to an
allowlist of entry-point names. Trust implications (also in docs/providers.md):

* A plugin is arbitrary Python code running inside the gateway process. It receives decrypted provider
  secrets for the credentials routed to it and could exfiltrate them, read process memory or the
  database file. Install only plugins you would trust with every secret in the vault.
* Plugins cannot *register over* built-in adapter types (name collisions are refused). This does not
  constrain what plugin code can do once imported: arbitrary code can monkeypatch anything in the
  process, so this is a guard against accidents, not a security boundary.
* Loading failures (including ``SystemExit`` raised at import) are reported and the plugin is skipped;
  only ``KeyboardInterrupt`` propagates.
* Allowlist entries are either ``"<distribution>:<entry-point name>"`` (recommended: binds the name to
  the installed distribution that provides it) or a bare entry-point name (weaker: any installed
  distribution can claim that name).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points

import httpx

from keyladder.providers.anthropic import AnthropicAdapter
from keyladder.providers.base import ProviderAdapter, ProviderProfile
from keyladder.providers.openai_compat import OpenAICompatAdapter

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "keyladder.providers"
AdapterFactory = Callable[[ProviderProfile, httpx.AsyncClient], ProviderAdapter]

BUILTIN_ADAPTERS: dict[str, AdapterFactory] = {
    "openai_compat": OpenAICompatAdapter,
    "anthropic": AnthropicAdapter,
    "mock": OpenAICompatAdapter,
}

_NAME = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


class UnknownAdapterType(LookupError):
    pass


@dataclass
class PluginLoadReport:
    loaded: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (name, reason)


class AdapterRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, AdapterFactory] = dict(BUILTIN_ADAPTERS)
        self._plugin_types: set[str] = set()

    @property
    def adapter_types(self) -> list[str]:
        return sorted(self._factories)

    def is_plugin(self, adapter_type: str) -> bool:
        return adapter_type in self._plugin_types

    def register(self, adapter_type: str, factory: AdapterFactory, *, plugin: bool = True) -> None:
        if not _NAME.match(adapter_type):
            raise ValueError(f"invalid adapter type name {adapter_type!r}")
        if adapter_type in self._factories:
            raise ValueError(f"adapter type {adapter_type!r} is already registered")
        self._factories[adapter_type] = factory
        if plugin:
            self._plugin_types.add(adapter_type)

    def create(self, profile: ProviderProfile, client: httpx.AsyncClient) -> ProviderAdapter:
        try:
            factory = self._factories[profile.adapter_type]
        except KeyError:
            raise UnknownAdapterType(profile.adapter_type) from None
        adapter = factory(profile, client)
        if not isinstance(adapter, ProviderAdapter):
            raise TypeError(f"adapter factory for {profile.adapter_type!r} did not return a ProviderAdapter")
        return adapter

    def load_plugins(
        self,
        *,
        enable_plugins: bool,
        allowed: frozenset[str] | None = None,
        discovered: Iterable[EntryPoint] | None = None,
    ) -> PluginLoadReport:
        """Load entry-point plugins if enabled. ``discovered`` is injectable for tests."""
        report = PluginLoadReport()
        if not enable_plugins:
            return report
        eps = list(discovered) if discovered is not None else list(entry_points(group=ENTRY_POINT_GROUP))
        for ep in sorted(eps, key=lambda e: e.name):
            if allowed is not None and not _allowed(ep, allowed):
                report.skipped.append((ep.name, "not in plugin allowlist"))
                continue
            if ep.name in self._factories:
                report.skipped.append((ep.name, "name collides with an existing adapter type"))
                continue
            try:
                factory = ep.load()
            except KeyboardInterrupt:
                raise
            except BaseException as exc:  # plugin code is untrusted; never crash the gateway (SystemExit too)
                report.skipped.append((ep.name, f"failed to load: {type(exc).__name__}"))
                log.warning("provider plugin %s failed to load: %s", ep.name, type(exc).__name__)
                continue
            if not callable(factory):
                report.skipped.append((ep.name, "entry point is not callable"))
                continue
            try:
                self.register(ep.name, factory)
            except ValueError as exc:
                report.skipped.append((ep.name, str(exc)))
                continue
            report.loaded.append(ep.name)
        return report


def _dist_name(ep: EntryPoint) -> str | None:
    dist = getattr(ep, "dist", None)
    name = getattr(dist, "name", None) if dist is not None else None
    return name.lower().replace("_", "-") if isinstance(name, str) else None


def _allowed(ep: EntryPoint, allowed: frozenset[str]) -> bool:
    qualified = {a for a in allowed if ":" in a}
    for entry in qualified:
        dist, _, name = entry.partition(":")
        if name == ep.name:
            return _dist_name(ep) == dist.lower().replace("_", "-")
    return ep.name in allowed


def default_registry(
    *, enable_plugins: bool = False, allowed: frozenset[str] | None = None
) -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.load_plugins(enable_plugins=enable_plugins, allowed=allowed)
    return reg
