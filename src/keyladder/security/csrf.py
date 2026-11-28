"""CSRF defences for the control plane.

Two independent checks on every state-changing admin request:

1. ``X-CSRF-Token`` must match the session's random request token (stored as a digest; compared in
   constant time). It is required on *every* authenticated request, not only mutations; see
   :mod:`keyladder.security.sessions`.
2. ``Origin`` (or, if absent, ``Referer``) must be exactly the origin the request was served on
   (``scheme://host[:port]`` from the Host header), or one of ``KEYLADDER_TRUSTED_ORIGINS``. Requests
   carrying neither header are rejected: every browser sends ``Origin`` on same-origin
   POST/PUT/PATCH/DELETE.

Login and first-run setup have no session yet, so they get the Origin check only.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from starlette.requests import Request

from keyladder.errors import ErrorCode, GatewayError
from keyladder.security.sessions import request_token_matches

CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _origin_of(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def served_origin(request: Request) -> str:
    host = request.headers.get("host", "")
    return f"{request.url.scheme}://{host}".lower()


def check_origin(request: Request, trusted_origins: list[str]) -> None:
    origin_header = request.headers.get("origin")
    if origin_header is not None:
        origin = _origin_of(origin_header) if origin_header != "null" else None
    else:
        referer = request.headers.get("referer")
        origin = _origin_of(referer) if referer else None
    if origin is None:
        raise GatewayError(ErrorCode.origin_rejected, "missing or invalid Origin header", 403)
    if origin != served_origin(request) and origin not in trusted_origins:
        raise GatewayError(ErrorCode.origin_rejected, "cross-origin request rejected", 403)


def check_csrf_token(request: Request, expected_digest: str) -> None:
    if not request_token_matches(request.headers.get(CSRF_HEADER), expected_digest):
        raise GatewayError(ErrorCode.csrf_failed, "missing or invalid CSRF token", 403)
