"""Content-Security-Policy: no 'unsafe-inline' styles; the SPA gets a per-response style nonce."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from keyladder.app import create_app
from keyladder.clock import FakeClock
from tests.conftest import make_settings

INDEX = (
    '<!doctype html><html><head><meta charset="utf-8"><title>Keyladder</title>'
    '<script type="module" src="/assets/index.js"></script></head><body><div id="root"></div></body></html>'
)


def _style_src(csp: str) -> str:
    match = re.search(r"style-src ([^;]*)", csp)
    assert match, csp
    return match.group(1).strip()


def test_api_responses_have_strict_style_src(data_dir: Path, setup_capture: Any) -> None:
    app = create_app(make_settings(data_dir), clock=FakeClock(), demo=False)
    with TestClient(app, base_url="http://localhost") as client:
        for path in ("/health/live", "/admin/api/me", "/v1/models"):
            csp = client.get(path).headers["content-security-policy"]
            assert _style_src(csp) == "'self'", (path, csp)
            assert "unsafe-inline" not in csp


def test_spa_index_gets_a_fresh_style_nonce(data_dir: Path, tmp_path: Path, setup_capture: Any) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text(INDEX)
    (static / "assets" / "index.js").write_text("console.log(1)")
    app = create_app(make_settings(data_dir), clock=FakeClock(), static_dir=static, demo=False)
    with TestClient(app, base_url="http://localhost") as client:
        nonces = []
        for path in ("/", "/providers/some/deep/link"):
            r = client.get(path)
            assert r.status_code == 200
            src = _style_src(r.headers["content-security-policy"])
            m = re.fullmatch(r"'self' 'nonce-([A-Za-z0-9_-]{22,})'", src)
            assert m, src
            assert f'<meta name="csp-nonce" content="{m.group(1)}">' in r.text
            assert r.headers["cache-control"] == "no-store"
            nonces.append(m.group(1))
        assert nonces[0] != nonces[1]
        asset = client.get("/assets/index.js")
        assert _style_src(asset.headers["content-security-policy"]) == "'self'"


def test_not_built_page_uses_no_inline_style_attribute(
    data_dir: Path, tmp_path: Path, setup_capture: Any
) -> None:
    app = create_app(make_settings(data_dir), clock=FakeClock(), static_dir=tmp_path / "missing", demo=False)
    with TestClient(app, base_url="http://localhost") as client:
        r = client.get("/")
        assert r.status_code == 200 and "Keyladder is running" in r.text
        assert "style=" not in r.text
        src = _style_src(r.headers["content-security-policy"])
        nonce = re.fullmatch(r"'self' 'nonce-([A-Za-z0-9_-]+)'", src)
        assert nonce and f'<style nonce="{nonce.group(1)}">' in r.text
