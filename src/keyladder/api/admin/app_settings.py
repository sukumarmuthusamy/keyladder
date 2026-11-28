"""Operational settings (paid usage switch, kill switch, retention, ...)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from keyladder.api.admin.common import StrictModel
from keyladder.api.deps import DB, Ctx, Principal
from keyladder.db.tx import write_tx
from keyladder.errors import invalid
from keyladder.services import app_settings

router = APIRouter(prefix="/settings", tags=["settings"])


class SettingsOut(BaseModel):
    values: dict[str, Any]
    descriptions: dict[str, str]


class SettingsPatch(StrictModel):
    values: dict[str, Any] = Field(min_length=1)
    confirm_paid_usage: bool = Field(
        default=False, description="must be true to turn paid_usage_enabled on (explicit opt-in)"
    )


def _out(values: dict[str, Any]) -> SettingsOut:
    return SettingsOut(
        values=values, descriptions={k: d.description for k, d in app_settings.SETTINGS.items()}
    )


@router.get("", response_model=SettingsOut)
async def get_settings(db: DB, _: Principal) -> SettingsOut:
    return _out(await app_settings.get_all(db))


@router.patch("", response_model=SettingsOut)
async def patch_settings(body: SettingsPatch, ctx: Ctx, db: DB, owner: Principal) -> SettingsOut:
    async with write_tx(db):
        try:
            await app_settings.apply_settings(
                db,
                body.values,
                actor=owner.actor,
                clock=ctx.clock,
                confirm_paid_usage=body.confirm_paid_usage,
            )
        except app_settings.PaidUsageConfirmationRequired as exc:
            raise invalid(
                "enabling paid usage requires confirm_paid_usage=true", param="confirm_paid_usage"
            ) from exc
        except app_settings.SettingError as exc:
            raise invalid(str(exc), param=exc.key) from exc
        return _out(await app_settings.get_all(db))
