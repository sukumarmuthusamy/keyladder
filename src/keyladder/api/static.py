"""Dashboard SPA serving with history fallback (non-API paths that are not files get index.html)."""

from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from keyladder.api.middleware import CSP
from keyladder.errors import not_found

STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "app"
RESERVED_PREFIXES = ("admin/", "v1/", "health/", "version", "openapi.json")

_NOT_BUILT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Keyladder</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style nonce="__NONCE__">body { font-family: system-ui, sans-serif; max-width: 40rem; margin: 3rem auto;
line-height: 1.5 }</style></head>
<body>
<h1>Keyladder is running</h1>
<p>The dashboard has not been built into this installation. The gateway API (<code>/v1</code>) and the
admin API (<code>/admin/api</code>) are available.</p>
<p>To build the dashboard from a source checkout:
<code>cd web &amp;&amp; npm ci &amp;&amp; npm run build</code>,
then restart Keyladder.</p>
</body></html>
"""


def _nonce_headers(nonce: str) -> dict[str, str]:
    """CSP for an HTML document: the global policy plus a per-response style nonce.

    The global policy is ``style-src 'self'`` (no ``'unsafe-inline'``). The dashboard's Radix menus,
    popovers and selects lock page scroll by injecting one small ``<style>`` element at runtime
    (``react-remove-scroll-bar``); the SPA reads this nonce from ``<meta name="csp-nonce">`` and hands it to
    that injector (``web/src/lib/cspNonce.ts``), so the element is allowed and nothing else inline is."""
    csp = CSP.replace("style-src 'self'", f"style-src 'self' 'nonce-{nonce}'", 1)
    return {"content-security-policy": csp, "cache-control": "no-store"}


def _with_nonce_meta(html: str, nonce: str) -> str:
    meta = f'<meta name="csp-nonce" content="{nonce}">'
    idx = html.find("<head>")
    if idx == -1:  # not a full document: leave it untouched (no nonce consumer)
        return html
    idx += len("<head>")
    return html[:idx] + meta + html[idx:]


def build_static_router(static_dir: Path = STATIC_DIR) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    root = static_dir.resolve()
    index = (root / "index.html").resolve()

    @router.get("/{path:path}")
    async def spa(path: str, request: Request) -> Response:
        if path.startswith(RESERVED_PREFIXES):
            raise not_found("resource")
        nonce = secrets.token_urlsafe(18)
        if not index.is_file():
            return HTMLResponse(_NOT_BUILT.replace("__NONCE__", nonce), headers=_nonce_headers(nonce))
        if path:
            candidate = (root / path).resolve()
            # index.html itself (also via /assets/../index.html) always goes through the HTML branch below:
            # nonce meta, nonce CSP and no-store, exactly like the history fallback (review I2).
            if candidate.is_relative_to(root) and candidate.is_file() and candidate != index:
                headers = {}
                if path.startswith("assets/"):
                    headers["cache-control"] = "public, max-age=31536000, immutable"
                return FileResponse(candidate, headers=headers)
        html = _with_nonce_meta(index.read_text(encoding="utf-8"), nonce)
        return HTMLResponse(html, headers=_nonce_headers(nonce))

    return router
