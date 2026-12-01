"""``/version`` build metadata (review m1) and ``KEYLADDER_DEMO`` read from ``.env`` (m3)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from keyladder.build_info import PROTOCOLS, git_sha_from_checkout
from keyladder.clock import FakeClock
from keyladder.services.inference_setup import demo_requested
from keyladder.settings import Settings
from tests.conftest import make_settings

SHA = "0123456789abcdef0123456789abcdef01234567"


def test_version_reports_build_sha_and_protocols(
    data_dir: Path, clock: FakeClock, setup_capture: object
) -> None:
    from keyladder.app import create_app

    app = create_app(make_settings(data_dir, build_sha=SHA.upper()), clock=clock)
    with TestClient(app, base_url="http://localhost") as client:
        body = client.get("/version").json()
    assert body["name"] == "keyladder" and body["version"]
    assert body["git_sha"] == SHA
    assert body["protocols"] == ["openai.chat", "anthropic.messages", "openai.embeddings"]
    assert list(PROTOCOLS) == body["protocols"]


def test_build_sha_from_environment(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    monkeypatch.setenv("KEYLADDER_BUILD_SHA", SHA[:12])
    assert Settings(_env_file=None, data_dir=data_dir).build_sha == SHA[:12]  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "v1.0-3-gabc", "<script>", "abc", "z" * 40])
def test_non_hex_build_sha_is_ignored(value: str, data_dir: Path) -> None:
    assert make_settings(data_dir, build_sha=value).build_sha is None


def test_git_sha_read_from_a_checkout(tmp_path: Path) -> None:
    git = tmp_path / "repo" / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text(SHA + "\n")
    pkg = tmp_path / "repo" / "src" / "keyladder"
    pkg.mkdir(parents=True)
    assert git_sha_from_checkout(pkg) == SHA
    # packed refs
    (git / "refs" / "heads" / "main").unlink()
    (git / "packed-refs").write_text(f"# pack-refs with: peeled\n{SHA} refs/heads/main\n")
    assert git_sha_from_checkout(pkg) == SHA
    # detached HEAD
    (git / "HEAD").write_text(SHA.upper() + "\n")
    assert git_sha_from_checkout(pkg) == SHA
    # a ref outside refs/ or garbage is never followed or echoed
    (git / "HEAD").write_text("ref: ../../etc/passwd\n")
    assert git_sha_from_checkout(pkg) is None
    (git / "HEAD").write_text("not a sha\n")
    assert git_sha_from_checkout(pkg) is None
    assert git_sha_from_checkout(tmp_path / "elsewhere") is None


def test_demo_is_read_from_the_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = tmp_path / "demo.env"
    env.write_text("KEYLADDER_DEMO=1\nKEYLADDER_PORT=8798\n")
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=str(env), data_dir=tmp_path / "data")  # type: ignore[call-arg]
    assert settings.demo is True and settings.port == 8798
    assert demo_requested(None, settings) is True
    assert demo_requested(False, settings) is False  # an explicit argument wins
    off = Settings(_env_file=None, data_dir=tmp_path / "data")  # type: ignore[call-arg]
    assert off.demo is False and demo_requested(None, off) is False
    assert demo_requested(True, off) is True  # `serve --demo`


def test_demo_setting_turns_on_demo_mode(data_dir: Path, clock: FakeClock, setup_capture: object) -> None:
    from keyladder.app import create_app

    assert create_app(make_settings(data_dir, demo=True), clock=clock).state.demo is True
    assert create_app(make_settings(data_dir), clock=clock).state.demo is False
    assert create_app(make_settings(data_dir), clock=clock, demo=True).state.demo is True


def test_env_example_lists_demo_and_env_file() -> None:
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    assert "KEYLADDER_DEMO=" in text
    assert "KEYLADDER_ENV_FILE" in text
