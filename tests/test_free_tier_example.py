"""examples/free-tier-ladder.yaml parses, validates and applies (fake secrets, in-process only)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from sqlalchemy import select

from keyladder.clock import FakeClock
from keyladder.db.models import Credential, Limit, ProviderConfig, QuotaPool
from keyladder.db.tx import write_tx
from keyladder.runtime import open_runtime
from keyladder.services.audit import CLI
from keyladder.services.catalog_sync import sync_catalog
from keyladder.services.config_io import apply_document, parse_document
from tests.conftest import make_settings

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "free-tier-ladder.yaml"
FAKE = {
    "KEYLADDER_SECRET_GROQ": "gsk_FAKEexample000000000000000000001",
    "KEYLADDER_SECRET_GEMINI_A": "AIzaFAKEexampleGEMINIA00000000000002",
    "KEYLADDER_SECRET_GEMINI_B": "AIzaFAKEexampleGEMINIB00000000000003",
    "KEYLADDER_SECRET_NVIDIA": "nvapi-FAKE-example-000000000000004",
    "KEYLADDER_SECRET_CLOUDFLARE": "cf-FAKE-example-token-00000000000005",
    "KEYLADDER_SECRET_OPENROUTER": "sk-or-v1-FAKEexample0000000000000006",
}


def test_example_only_references_secrets() -> None:
    text = EXAMPLE.read_text()
    for credential in yaml.safe_load(text)["credentials"]:
        assert credential["secret"].startswith("${KEYLADDER_SECRET_"), credential["name"]
    for value in FAKE.values():
        assert value not in text


async def _apply(text: str, data_dir: Path, clock: FakeClock) -> None:
    rt = await open_runtime(make_settings(data_dir), clock)
    try:
        async with rt.sessionmaker() as db, write_tx(db):
            await sync_catalog(db, clock=clock)
        async with rt.sessionmaker() as db, write_tx(db):
            result = await apply_document(
                db, parse_document(text), master=rt.master_key, clock=clock, actor=CLI, environ=FAKE
            )
            assert not any("error" in w.lower() for w in result.warnings), result.warnings
        async with rt.sessionmaker() as db:
            creds = {c.name: c for c in (await db.execute(select(Credential))).scalars()}
            pools = {p.id: p.name for p in (await db.execute(select(QuotaPool))).scalars()}
            limits = (await db.execute(select(Limit))).scalars().all()
            provider = (
                await db.execute(select(ProviderConfig).where(ProviderConfig.provider_slug == "cloudflare"))
            ).scalar_one_or_none()
        assert sorted(c.priority for c in creds.values()) == [10, 20, 30, 40, 50, 60]
        # two Gemini accounts: two pools, never shared
        assert pools[creds["gemini-a"].pool_id] != pools[creds["gemini-b"].pool_id]  # type: ignore[index]
        assert all(not c.paid_allowed for c in creds.values())
        assert len(limits) == 10
        _check_provider(text, provider)
    finally:
        await rt.close()


def _check_provider(text: str, provider: ProviderConfig | None) -> None:
    if "\nproviders:" in text:
        assert provider is not None and provider.settings["account_id"] == "0123456789abcdef0123456789abcdef"
    else:
        assert provider is None  # the account id is opt-in: Cloudflare is skipped until it is set


async def test_example_applies_as_shipped(data_dir: Path, clock: FakeClock) -> None:
    await _apply(EXAMPLE.read_text(), data_dir, clock)


async def test_example_applies_with_the_cloudflare_account_id(data_dir: Path, clock: FakeClock) -> None:
    lines = EXAMPLE.read_text().splitlines()
    start = lines.index("# providers:")
    for i in range(start, start + 4):
        lines[i] = lines[i].replace("# ", "", 1)
    await _apply("\n".join(lines) + "\n", data_dir, clock)


def test_cli_dry_run_validates_the_example(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``keyladder apply examples/free-tier-ladder.yaml --dry-run`` on a fresh data dir (catalog synced by
    the command itself) shows the plan and writes nothing."""
    from typer.testing import CliRunner

    from keyladder.cli import app

    mp = monkeypatch
    mp.setenv("KEYLADDER_DATA_DIR", str(data_dir))
    for name, value in FAKE.items():
        mp.setenv(name, value)
    result = CliRunner().invoke(app, ["apply", str(EXAMPLE), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "dry run, nothing written" in result.output
    assert "secret groq/groq-free <- ${KEYLADDER_SECRET_GROQ}" in result.output
    for value in FAKE.values():
        assert value not in result.output
