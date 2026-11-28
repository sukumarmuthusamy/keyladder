"""Audit trail. Every control-plane mutation records one event; details must be non-secret."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import AuditEvent
from keyladder.ids import new_ulid

_FORBIDDEN_DETAIL_KEYS = frozenset(
    {"secret", "token", "password", "password_hash", "api_key", "plaintext", "ciphertext", "master_key"}
)


@dataclass(frozen=True)
class Actor:
    """Who performed an action: ``owner:<username>``, ``cli`` or ``system``."""

    name: str
    request_id: str | None = None
    source_ip_hash: str | None = None


SYSTEM = Actor("system")
CLI = Actor("cli")


def _check_value(value: Any) -> None:
    if isinstance(value, dict):
        _check_details(value)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_value(item)


def _check_details(details: dict[str, Any]) -> dict[str, Any]:
    for key, value in details.items():
        if str(key).lower() in _FORBIDDEN_DETAIL_KEYS:
            raise ValueError(f"audit details must not contain {key!r}")
        _check_value(value)
    return details


async def record_audit(
    db: AsyncSession,
    actor: Actor,
    action: str,
    resource_type: str,
    resource_id: str | None,
    *,
    clock: Clock,
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    event = AuditEvent(
        id=new_ulid(clock),
        ts=clock.now(),
        actor=actor.name,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        request_id=actor.request_id,
        source_ip_hash=actor.source_ip_hash,
        details=_check_details(dict(details or {})),
    )
    db.add(event)
    await db.flush()
    return event


def changed_fields(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """``{field: {"from": old, "to": new}}`` for fields whose value changed (non-secret fields only)."""
    out: dict[str, Any] = {}
    for key, new in after.items():
        old = before.get(key)
        if old != new:
            out[key] = {"from": _jsonable(old), "to": _jsonable(new)}
    return out


def _jsonable(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value
