"""Pure-ASGI middleware: request id, Host allowlist, body size limit, security headers, access log.

Ordering (outermost first): request id, access log, security headers, Host allowlist, body limit, error
boundary, application.
Every rejection is rendered with the same error envelopes as the application.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, MutableMapping
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from keyladder.errors import ErrorCode, GatewayError, envelope_for_path
from keyladder.ids import is_safe_client_request_id, new_request_id

access_log = logging.getLogger("keyladder.access")

REQUEST_ID_HEADER = b"x-request-id"
CLIENT_REQUEST_ID_HEADER = b"x-client-request-id"

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (b"content-security-policy", CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (
        b"permissions-policy",
        b"camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()",
    ),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return str(value.decode("latin-1"))
    return None


def request_id_of(scope: Scope) -> str | None:
    state = scope.get("state") or {}
    value = state.get("request_id")
    return value if isinstance(value, str) else None


async def send_error(scope: Scope, send: Send, error: GatewayError) -> None:
    request_id = request_id_of(scope)
    body = json.dumps(error.body(envelope_for_path(scope.get("path", "")), request_id)).encode("utf-8")
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    headers.extend((k.encode(), v.encode()) for k, v in error.headers().items())
    await send({"type": "http.response.start", "status": error.http_status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class RequestIdMiddleware:
    """Assigns ``scope.state.request_id`` (always server-generated, ``req_<ULID>``) and echoes it in
    ``x-request-id``. A safe client-supplied ``x-request-id`` is kept as ``client_request_id`` and echoed
    in ``x-client-request-id`` (it is never used as a primary key, so duplicates cannot collide)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state: MutableMapping[str, Any] = scope.setdefault("state", {})
        request_id = new_request_id()
        state["request_id"] = request_id
        supplied = _header(scope, REQUEST_ID_HEADER)
        client_id = supplied if supplied and is_safe_client_request_id(supplied) else None
        state["client_request_id"] = client_id

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((REQUEST_ID_HEADER, request_id.encode()))
                if client_id:
                    headers.append((CLIENT_REQUEST_ID_HEADER, client_id.encode()))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_id)


class AccessLogMiddleware:
    """Logs method, path (never the query string), status and duration."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = {"code": 500}

        async def capture(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            access_log.info(
                "%s %s %s",
                scope.get("method"),
                scope.get("path"),
                status["code"],
                extra={
                    "event": "http_request",
                    "request_id": request_id_of(scope),
                    "method": scope.get("method"),
                    "path": scope.get("path"),
                    "status": status["code"],
                    "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                },
            )


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, *, hsts: Callable[[Scope], bool]) -> None:
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def add_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                headers.extend(h for h in SECURITY_HEADERS if h[0] not in present)
                if self.hsts(scope):
                    headers.append((b"strict-transport-security", b"max-age=31536000"))
                if scope.get("path", "").startswith(("/admin/", "/v1/")) and b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, add_headers)


def host_allowed(host_header: str | None, allowed: list[str]) -> bool:
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return False
        name = host[: end + 1]
        rest = host[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return False
    else:
        name, _, port = host.partition(":")
        if port and not port.isdigit():
            return False
    for pattern in allowed:
        if pattern == "*" or name == pattern:
            return True
        if pattern.startswith("*.") and name.endswith(pattern[1:]) and name != pattern[2:]:
            return True
    return False


class HostAllowlistMiddleware:
    """DNS-rebinding protection: reject requests whose Host header is not allowlisted."""

    def __init__(self, app: ASGIApp, *, allowed_hosts: list[str]) -> None:
        self.app = app
        self.allowed = allowed_hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not host_allowed(_header(scope, b"host"), self.allowed):
            await send_error(scope, send, GatewayError(ErrorCode.invalid_host, "invalid Host header", 400))
            return
        await self.app(scope, receive, send)


class BodySizeLimitMiddleware:
    """Rejects bodies larger than ``max_bytes`` (declared via Content-Length or counted while streaming)."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _too_large(self) -> GatewayError:
        return GatewayError(ErrorCode.request_too_large, f"request body exceeds {self.max_bytes} bytes", 413)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _header(scope, b"content-length")
        if declared is not None:
            if not declared.isdigit():
                await send_error(
                    scope, send, GatewayError(ErrorCode.invalid_request, "bad Content-Length", 400)
                )
                return
            if int(declared) > self.max_bytes:
                await send_error(scope, send, self._too_large())
                return
        if declared is not None or scope.get("method") in ("GET", "HEAD", "OPTIONS"):
            # Content-Length framing is enforced by the server; nothing more to count.
            await self.app(scope, receive, send)
            return
        # Chunked body: buffer up to the limit before the application sees it, then replay it.
        chunks: list[bytes] = []
        received = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            received += len(body)
            if received > self.max_bytes:
                await send_error(scope, send, self._too_large())
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


error_log = logging.getLogger("keyladder.errors")


class ErrorBoundaryMiddleware:
    """Innermost safety net: an unhandled exception becomes a generic 500 envelope *inside* the middleware
    stack, so it still carries the request id and security headers and never exposes a stack trace."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            error_log.error(
                "unhandled error on %s %s",
                scope.get("method"),
                scope.get("path"),
                exc_info=exc,
                extra={"request_id": request_id_of(scope)},
            )
            if started:
                raise
            await send_error(
                scope, send, GatewayError(ErrorCode.internal_error, "internal server error", 500)
            )
