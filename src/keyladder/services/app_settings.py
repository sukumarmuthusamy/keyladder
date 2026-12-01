"""Operational settings stored in the ``app_settings`` table (edited through the admin API)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import AppSetting
from keyladder.services.audit import Actor, record_audit

CAPABILITY_POLICIES = ("reject", "allow", "warn")


@dataclass(frozen=True)
class SettingDef:
    default: Any
    validate: Callable[[Any], Any]
    description: str


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("must be true or false")
    return value


def _days(minimum: int, maximum: int) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"must be an integer between {minimum} and {maximum}")
        return value

    return check


def _choice(options: tuple[str, ...]) -> Callable[[Any], str]:
    def check(value: Any) -> str:
        if value not in options:
            raise ValueError(f"must be one of {', '.join(options)}")
        return str(value)

    return check


SETTINGS: dict[str, SettingDef] = {
    "paid_usage_enabled": SettingDef(
        False, _bool, "Master switch for paid upstream usage (each credential must also opt in)."
    ),
    "kill_switch": SettingDef(False, _bool, "Refuse all data-plane traffic immediately."),
    "content_capture": SettingDef(
        False,
        _bool,
        "Store the request messages and response text of each chat/messages trace, scrubbed of known "
        "secrets, for content_capture_retention_hours (off by default; prompts may contain personal data).",
    ),
    "content_capture_retention_hours": SettingDef(
        24, _days(1, 168), "Hours to keep captured content before the reconciler deletes it (1-168)."
    ),
    "trace_retention_days": SettingDef(14, _days(1, 3650), "Days to keep request traces."),
    "audit_retention_days": SettingDef(90, _days(1, 3650), "Days to keep audit events."),
    "unknown_capability_policy": SettingDef(
        "reject", _choice(CAPABILITY_POLICIES), "What routing does when a required capability is unknown."
    ),
}


class SettingError(ValueError):
    def __init__(self, key: str, message: str) -> None:
        super().__init__(f"{key}: {message}")
        self.key = key


class PaidUsageConfirmationRequired(SettingError):
    def __init__(self) -> None:
        super().__init__("paid_usage_enabled", "turning paid usage on requires explicit confirmation")


def validate_updates(updates: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in updates.items():
        definition = SETTINGS.get(key)
        if definition is None:
            raise SettingError(key, "unknown setting")
        try:
            clean[key] = definition.validate(value)
        except ValueError as exc:
            raise SettingError(key, str(exc)) from exc
    return clean


async def get_all(db: AsyncSession) -> dict[str, Any]:
    rows = (await db.execute(select(AppSetting))).scalars().all()
    stored = {row.key: row.value for row in rows if row.key in SETTINGS}
    return {key: stored.get(key, definition.default) for key, definition in SETTINGS.items()}


async def get_setting(db: AsyncSession, key: str) -> Any:
    if key not in SETTINGS:
        raise KeyError(key)
    row = await db.get(AppSetting, key)
    return row.value if row is not None else SETTINGS[key].default


async def set_many(db: AsyncSession, updates: dict[str, Any], *, clock: Clock) -> dict[str, Any]:
    """Validate and upsert; returns ``{key: {"from", "to"}}`` for values that changed."""
    clean = validate_updates(updates)
    current = await get_all(db)
    changes: dict[str, Any] = {}
    for key, value in clean.items():
        if current[key] == value:
            continue
        row = await db.get(AppSetting, key)
        if row is None:
            db.add(AppSetting(key=key, value=value, updated_at=clock.now()))
        else:
            row.value = value
            row.updated_at = clock.now()
        changes[key] = {"from": current[key], "to": value}
    await db.flush()
    return changes


async def seed_defaults(db: AsyncSession, *, clock: Clock) -> None:
    """Insert rows for missing settings so the table documents the effective values."""
    existing = set((await db.execute(select(AppSetting.key))).scalars().all())
    for key, definition in SETTINGS.items():
        if key not in existing:
            db.add(AppSetting(key=key, value=definition.default, updated_at=clock.now()))
    await db.flush()


async def apply_settings(
    db: AsyncSession,
    updates: dict[str, Any],
    *,
    actor: Actor,
    clock: Clock,
    confirm_paid_usage: bool,
) -> dict[str, Any]:
    """The single write path for operational settings (admin API and ``apply``).

    Turning ``paid_usage_enabled`` from off to on requires ``confirm_paid_usage``. Every changed key gets
    its own audit event: ``settings.paid_usage`` for the paid switch, ``settings.update`` otherwise."""
    clean = validate_updates(updates)
    turning_on = clean.get("paid_usage_enabled") is True
    if turning_on and not confirm_paid_usage and await get_setting(db, "paid_usage_enabled") is not True:
        raise PaidUsageConfirmationRequired()
    changes = await set_many(db, clean, clock=clock)
    for key, change in changes.items():
        action = "settings.paid_usage" if key == "paid_usage_enabled" else "settings.update"
        await record_audit(
            db,
            actor,
            action,
            "setting",
            key,
            clock=clock,
            details={"from": change["from"], "to": change["to"]},
        )
    return changes
