"""Application context stored on ``app.state.ctx`` (built in the lifespan)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from keyladder.clock import Clock
from keyladder.security.crypto import IdentifierHasher, MasterKey
from keyladder.security.local_peers import LocalPeers
from keyladder.security.sessions import SessionLifetimes
from keyladder.security.throttle import LoginThrottle
from keyladder.services.credentials import CredentialTester
from keyladder.settings import Settings

if TYPE_CHECKING:
    from fastapi import FastAPI

BackgroundTask = Callable[["FastAPI"], Awaitable[None]]


@dataclass
class AppContext:
    settings: Settings
    clock: Clock
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    master_key: MasterKey
    hasher: IdentifierHasher
    throttle: LoginThrottle
    credential_tester: CredentialTester
    local_peers: LocalPeers = field(default_factory=LocalPeers.none)
    lifetimes: SessionLifetimes = field(init=False)

    def __post_init__(self) -> None:
        self.lifetimes = SessionLifetimes.from_settings(self.settings)
