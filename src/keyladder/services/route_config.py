"""Route configuration validation hook.

The route config schema belongs to the routing package. The control plane persists configs as immutable
JSON versions and validates them through, in order of preference:

1. a validator registered with :func:`set_route_config_validator` (the integration layer may do this), or
2. ``keyladder.routing.config.validate_route_config(config) -> dict`` or, failing that,
   ``keyladder.routing.config.parse_route_config(config) -> pydantic model`` if either exists.

A validator returns the normalised config or raises ``ValueError`` with a client-safe message. Without
either, only structural checks apply (JSON object, bounded size and depth).
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

MAX_CONFIG_BYTES = 64 * 1024
MAX_DEPTH = 16

Validator = Callable[[dict[str, Any]], Any]
_registered: Validator | None = None


class RouteConfigError(ValueError):
    pass


def set_route_config_validator(validator: Validator | None) -> None:
    global _registered
    _registered = validator


def _depth(value: Any, level: int = 0) -> int:
    if level > MAX_DEPTH:
        return level
    if isinstance(value, dict):
        return max([level, *(_depth(v, level + 1) for v in value.values())])
    if isinstance(value, list):
        return max([level, *(_depth(v, level + 1) for v in value)])
    return level


def _describe(exc: ValidationError) -> str:
    """``loc: message`` for the first few errors, without echoing submitted values."""
    parts = []
    for err in exc.errors()[:3]:
        loc = ".".join(str(p) for p in err.get("loc", ())) or "config"
        parts.append(f"{loc}: {err.get('msg', 'invalid value')}")
    return "; ".join(parts)


def _discover() -> Validator | None:
    if _registered is not None:
        return _registered
    try:
        module = importlib.import_module("keyladder.routing.config")
    except ImportError:
        return None
    for name in ("validate_route_config", "parse_route_config"):
        candidate = getattr(module, name, None)
        if callable(candidate):
            return candidate  # type: ignore[no-any-return]
    return None


def check_structure(config: object) -> dict[str, Any]:
    """Structural checks only (JSON object, bounded size and depth). Route drafts are stored after this
    check, so work in progress can be saved before it is schema-valid; publishing validates fully."""
    if not isinstance(config, dict):
        raise RouteConfigError("route config must be a JSON object")
    try:
        encoded = json.dumps(config, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise RouteConfigError("route config must be JSON-serialisable") from exc
    if len(encoded.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise RouteConfigError(f"route config exceeds {MAX_CONFIG_BYTES} bytes")
    if _depth(config) > MAX_DEPTH:
        raise RouteConfigError(f"route config nests deeper than {MAX_DEPTH} levels")
    return config


def validate_route_config(raw: Any) -> dict[str, Any]:
    config = check_structure(raw)
    validator = _discover()
    if validator is None:
        return config
    try:
        result = validator(config)
    except RouteConfigError:
        raise
    except ValidationError as exc:
        raise RouteConfigError(_describe(exc)) from exc
    except ValueError as exc:
        raise RouteConfigError(str(exc)) from exc
    if hasattr(result, "model_dump"):
        result = result.model_dump(mode="json")
    if not isinstance(result, dict):
        raise RouteConfigError("route config validator returned an invalid result")
    return result
