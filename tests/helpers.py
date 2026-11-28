"""Helpers shared by foundation tests."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.clock import Clock
from keyladder.db.engine import create_engine, create_sessionmaker
from keyladder.db.models import UsageEntry
from keyladder.db.tx import write_tx
from keyladder.ids import new_ulid
from keyladder.security.crypto import MasterKey
from keyladder.services import credentials as creds
from keyladder.settings import Settings


async def add_credential(
    maker: async_sessionmaker[AsyncSession],
    master: MasterKey,
    clock: Clock,
    *,
    provider: str = "openai",
    name: str = "main",
    secret: str = "sk-proj-SECRETVALUE-0123456789abcdef",  # noqa: S107 - test fixture value
) -> str:
    async with maker() as db, write_tx(db):
        row = creds.new_credential(master, provider_slug=provider, name=name, secret=secret, clock=clock)
        await creds.add_credential(db, row)
        return row.id


async def add_usage(maker: async_sessionmaker[AsyncSession], clock: Clock, **fields: Any) -> str:
    async with maker() as db, write_tx(db):
        values: dict[str, Any] = {
            "id": new_ulid(clock),
            "request_id": "req_test",
            "created_at": clock.now(),
            "kind": "attempt",
            "state": "settled",
            "usage_confidence": "observed",
        }
        values.update(fields)
        row = UsageEntry(**values)
        db.add(row)
        return row.id


def run_db[T](settings: Settings, fn: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]) -> T:
    """Run ``fn(sessionmaker)`` on a fresh engine for ``settings`` (from synchronous test code)."""

    async def go() -> T:
        engine = create_engine(settings.resolved_database_url)
        try:
            return await fn(create_sessionmaker(engine))
        finally:
            await engine.dispose()

    return asyncio.run(go())
