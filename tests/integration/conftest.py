"""Fixtures for integration tests (real gateway + real SDKs + mock upstreams, no sockets)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration.harness import CAPS_JSON, CAPS_TEXT, CAPS_TOOLS, Harness, harness, model_doc


@pytest.fixture
async def h(data_dir: Path, setup_capture: Any) -> AsyncIterator[Harness]:
    async with harness(data_dir) as hh:
        yield hh


LADDER_MODELS = [
    model_doc("gemini", "mock-text", CAPS_TEXT),
    model_doc("nvidia", "mock-text", CAPS_TEXT),
    model_doc("nvidia", "mock-tools", CAPS_TOOLS),
    model_doc("openrouter", "mock-text", CAPS_TEXT),
    model_doc("groq", "mock-text", CAPS_TEXT),
    model_doc("groq", "mock-tools", CAPS_TOOLS),
    model_doc("groq", "mock-json", CAPS_JSON),
]


def ladder_doc() -> dict[str, Any]:
    """The strict 5-credential ladder across 4 providers (Gemini x2, NVIDIA, OpenRouter, Groq)."""
    text = [{"model": "mock-text", "rank": 0}]
    return {
        "projects": [{"slug": "app", "name": "App"}, {"slug": "other", "name": "Other"}],
        "models": LADDER_MODELS,
        "credentials": [
            {
                "provider": "gemini",
                "name": "Gemini-Primary",
                "secret": "${SECRET_GEMINI_PRIMARY}",
                "priority": 1,
                "models": text,
            },
            {
                "provider": "gemini",
                "name": "Gemini-Secondary",
                "secret": "${SECRET_GEMINI_SECONDARY}",
                "priority": 2,
                "models": text,
            },
            {
                "provider": "nvidia",
                "name": "NVIDIA",
                "secret": "${SECRET_NVIDIA}",
                "priority": 3,
                "models": [{"model": "mock-text", "rank": 0}, {"model": "mock-tools", "rank": 1}],
            },
            {
                "provider": "openrouter",
                "name": "OpenRouter",
                "secret": "${SECRET_OPENROUTER}",
                "priority": 4,
                "models": text,
            },
            {
                "provider": "groq",
                "name": "Groq",
                "secret": "${SECRET_GROQ}",
                "priority": 5,
                "models": [
                    {"model": "mock-text", "rank": 0},
                    {"model": "mock-tools", "rank": 1},
                    {"model": "mock-json", "rank": 2},
                ],
            },
        ],
    }


@pytest.fixture
async def ladder(h: Harness) -> Harness:
    await h.apply(ladder_doc())
    token, _ = await h.create_key("app")
    h.keys["app"] = token
    return h


BACKENDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)]


@pytest.fixture(params=BACKENDS)
async def hb(request: pytest.FixtureRequest, data_dir: Path, setup_capture: Any) -> AsyncIterator[Harness]:
    url = None
    if request.param == "postgres":
        if not os.environ.get("KEYLADDER_TEST_PG_URL"):
            pytest.skip("set KEYLADDER_TEST_PG_URL to run PostgreSQL tests")
        from sqlalchemy import text

        from keyladder.db.engine import create_engine

        url = os.environ["KEYLADDER_TEST_PG_URL"]
        engine = create_engine(url)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()
    async with harness(data_dir, database_url=url) as hh:
        hh.keys["backend"] = request.param
        yield hh
