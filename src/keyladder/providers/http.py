"""HTTP plumbing shared by the built-in adapters.

Invariants enforced here:

* redirects are never followed (``follow_redirects=False`` on every send; a 3xx is an error);
* request/response headers and secrets are never logged; upstream error text is scrubbed;
* error bodies are read with a size cap;
* streaming responses are always closed (on completion, on error, and when the consumer stops early).
"""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import urlsplit

import httpx

from keyladder.catalog.egress import EgressError, validate_base_url
from keyladder.protocol.openai_chat import ChatCompletionChunk, estimate_request_input_tokens
from keyladder.protocol.sse import SSEDecoder, SSEError, SSEEvent
from keyladder.providers.base import (
    AdapterRequest,
    ErrorClass,
    RateLimitInfo,
    StreamSummary,
    UpstreamError,
    UsageConfidence,
    UsageReport,
    estimate_usage,
    parse_rate_limit_headers,
)

MAX_ERROR_BODY_BYTES = 64 * 1024
MAX_RESPONSE_BODY_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class UpstreamNetwork:
    """Owner-configured route to providers (``KEYLADDER_UPSTREAM_PROXY`` / ``_CA_BUNDLE``)."""

    proxy: str | None = None
    ca_bundle: str | None = None


_upstream = UpstreamNetwork()

#: Hosts that never go through the upstream proxy (local providers such as Ollama).
_LOCAL_MOUNTS = ("all://localhost", "all://127.0.0.1", "all://[::1]")


def configure_upstream(proxy: str | None, ca_bundle: str | None) -> None:
    """Set the process-wide upstream route and switch the default egress guard to proxy mode.

    With a proxy, the proxy resolves provider hostnames, and this host may not be able to. The egress guard
    then accepts a public hostname it cannot resolve (IP literals and local names are still refused).
    """
    global _upstream, _default_guard
    _upstream = UpstreamNetwork(proxy=proxy, ca_bundle=ca_bundle)
    _default_guard = EgressGuard(allow_unresolved=proxy is not None)


def apply_upstream_settings(settings: Any) -> None:
    """Apply ``KEYLADDER_UPSTREAM_PROXY`` / ``_CA_BUNDLE`` when set. Never resets an existing route, so a
    throwaway in-process app (eval lab) cannot switch a running server's proxy off."""
    proxy = getattr(settings, "upstream_proxy", None)
    ca = getattr(settings, "upstream_ca_bundle", None)
    if proxy or ca:
        configure_upstream(proxy, str(ca) if ca else None)


def upstream_network() -> UpstreamNetwork:
    return _upstream


def make_http_client(
    *,
    proxy: str | None = None,
    max_connections: int = 100,
    verify: bool | str | None = None,
) -> httpx.AsyncClient:
    """Default client for adapters: no redirects, no environment trust (no ``.netrc`` credentials or
    implicit proxies), conservative pool. Uses the owner-configured upstream proxy and CA bundle
    (``configure_upstream``) unless ``proxy``/``verify`` are passed; loopback hosts bypass the proxy."""
    proxy = proxy if proxy is not None else _upstream.proxy
    if verify is None:
        verify = True
        if _upstream.ca_bundle:
            verify = ssl.create_default_context(cafile=_upstream.ca_bundle)  # type: ignore[assignment]
    limits = httpx.Limits(max_connections=max_connections, max_keepalive_connections=20)
    mounts: dict[str, httpx.AsyncBaseTransport | None] | None = None
    if proxy:
        proxied = httpx.AsyncHTTPTransport(
            proxy=proxy, verify=verify, limits=limits, trust_env=False, retries=0
        )
        direct = httpx.AsyncHTTPTransport(verify=verify, limits=limits, trust_env=False, retries=0)
        mounts = {pattern: direct for pattern in _LOCAL_MOUNTS}
        mounts["all://"] = proxied
    return httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        verify=verify,
        mounts=mounts,
        limits=limits,
        timeout=httpx.Timeout(60.0, connect=10.0),
        headers={"User-Agent": "keyladder"},
    )


def compute_timeout(connect_s: float, read_s: float, remaining_s: float | None) -> httpx.Timeout:
    """httpx timeouts bounded by the attempt deadline. Raises ``connect_timeout`` if already expired."""
    if remaining_s is not None and remaining_s <= 0:
        raise UpstreamError(
            ErrorClass.CONNECT_TIMEOUT, safe_message="deadline exceeded before dispatch", request_sent=False
        )
    if remaining_s is not None:
        connect_s = min(connect_s, remaining_s)
        read_s = min(read_s, remaining_s)
    return httpx.Timeout(connect=connect_s, read=read_s, write=connect_s, pool=connect_s)


def map_transport_error(exc: BaseException, *, streaming_committed: bool = False) -> UpstreamError:
    """Map an httpx exception to an ``UpstreamError`` by phase.

    ``streaming_committed``: at least one chunk was already yielded to the consumer, so any read failure
    is ``stream_interrupted``.
    """
    name = type(exc).__name__
    if isinstance(exc, httpx.ConnectTimeout | httpx.PoolTimeout):
        return UpstreamError(ErrorClass.CONNECT_TIMEOUT, safe_message=f"{name}", request_sent=False)
    if isinstance(exc, httpx.ConnectError | httpx.ProxyError | httpx.UnsupportedProtocol):
        return UpstreamError(ErrorClass.CONNECT_ERROR, safe_message=f"{name}", request_sent=False)
    if isinstance(exc, httpx.WriteTimeout | httpx.WriteError):
        return UpstreamError(
            ErrorClass.CONNECT_ERROR, safe_message=f"{name} while sending", request_sent=False
        )
    if streaming_committed:
        return UpstreamError(
            ErrorClass.STREAM_INTERRUPTED, safe_message=f"{name} mid-stream", request_sent=True
        )
    if isinstance(exc, httpx.ReadTimeout | TimeoutError | httpx.TimeoutException):
        return UpstreamError(ErrorClass.READ_TIMEOUT, safe_message=f"{name}", request_sent=True)
    if isinstance(exc, httpx.ReadError | httpx.RemoteProtocolError):
        # The request was sent and the response was lost: like a read timeout, the upstream may have
        # processed and billed it, so it is "uncertain" (fallback only with retry_uncertain) (L10).
        return UpstreamError(
            ErrorClass.READ_TIMEOUT, safe_message=f"{name} (response lost)", request_sent=True
        )
    return UpstreamError(ErrorClass.UPSTREAM_UNAVAILABLE, safe_message=f"{name}", request_sent=True)


async def read_capped(
    response: httpx.Response, cap: int = MAX_ERROR_BODY_BYTES, *, swallow: bool = True
) -> bytes:
    """Read at most ``cap`` bytes. Transport errors are swallowed for error bodies (best effort) and
    re-raised for success bodies (``swallow=False``)."""
    buf = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            buf.extend(chunk)
            if len(buf) >= cap:
                break
    except httpx.HTTPError:
        if not swallow:
            raise
    return bytes(buf[:cap])


def parse_json_bytes(body: bytes) -> Any:
    """Decode upstream JSON; ``None`` for anything unparseable, including hostile nesting depth."""
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


#: cap for model listings / credential checks / embeddings bodies
MAX_AUX_BODY_BYTES = 8 * 1024 * 1024
#: wall-clock budget for one auxiliary call (idle read timeouts alone cannot bound a trickling body)
AUX_WALL_CLOCK_S = 30.0


async def send_bounded(
    client: httpx.AsyncClient,
    request: httpx.Request,
    *,
    cap: int = MAX_AUX_BODY_BYTES,
    wall_s: float = AUX_WALL_CLOCK_S,
) -> tuple[httpx.Response, bytes]:
    """Send without redirects, read at most ``cap`` bytes within ``wall_s`` seconds, always close.

    A success body larger than ``cap`` is ``malformed_response``; an error body is truncated.
    """
    try:
        async with asyncio.timeout(wall_s):
            resp = await client.send(request, stream=True, follow_redirects=False)
            try:
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > cap:
                        break
            finally:
                await resp.aclose()
    except TimeoutError:
        raise UpstreamError(
            ErrorClass.READ_TIMEOUT, safe_message="upstream exceeded the wall-clock budget", request_sent=True
        ) from None
    except httpx.HTTPError as exc:
        raise map_transport_error(exc) from None
    if len(buf) > cap:
        if resp.status_code < 300:
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                http_status=resp.status_code,
                safe_message=f"upstream response exceeds {cap} bytes",
                request_sent=True,
            )
        del buf[cap:]
    return resp, bytes(buf)


ErrorClassifier = Callable[[int | None, bytes, Mapping[str, str]], UpstreamError]


class EgressGuard:
    """Connect-time SSRF check, applied by the built-in adapters before every upstream request.

    Resolves the base URL's host (``resolver`` for tests; the event loop's ``getaddrinfo`` otherwise) and
    runs ``catalog.egress.validate_base_url`` on the result: metadata, link-local, multicast and reserved
    addresses are always refused; loopback/private/CGNAT only when the endpoint is local (profile
    ``is_local`` or ``AdapterRequest.allow_local``); plain http only for local addresses. Successful checks
    are cached for ``cache_ttl_s`` per (host, port, allow_local). Refusal raises ``UpstreamError
    (connect_error, provider_code="egress_refused", request_sent=False)`` before any byte is sent.

    Residual risk: httpx resolves the host again when connecting (no IP pinning), so a DNS-rebinding
    attacker who controls the domain can still win the race; the cache TTL bounds the window.
    """

    def __init__(
        self,
        *,
        resolver: Callable[[str, int], Iterable[str]] | None = None,
        cache_ttl_s: float = 30.0,
        allow_cgnat: bool = False,
        allow_unresolved: bool = False,
    ) -> None:
        self._resolver = resolver
        self._allow_cgnat = allow_cgnat
        #: proxy mode: a hostname this host cannot resolve is checked by name only (the proxy resolves it)
        self._allow_unresolved = allow_unresolved
        self._ttl = cache_ttl_s
        self._cache: dict[tuple[str, int, bool], float] = {}

    async def _resolve(self, host: str, port: int) -> list[str]:
        if self._resolver is not None:
            return list(self._resolver(host, port))
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return sorted({str(info[4][0]) for info in infos})

    async def check(self, url: str, *, allow_local: bool) -> None:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").rstrip(".").lower()
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise _egress_refused("invalid_url") from None
        key = (host, port, allow_local)
        now = time.monotonic()
        if self._cache.get(key, 0.0) > now:
            return
        try:
            addrs = await self._resolve(host, port) if host else []
        except (OSError, UnicodeError):
            addrs = []
        try:
            if not addrs and self._allow_unresolved and not allow_local:
                validate_base_url(url, allow_local=False, resolve=False, allow_cgnat=self._allow_cgnat)
            else:
                validate_base_url(
                    url, allow_local=allow_local, resolver=lambda _h, _p: addrs, allow_cgnat=self._allow_cgnat
                )
        except EgressError as exc:
            raise _egress_refused(exc.reason) from None
        self._cache[key] = now + self._ttl


def _egress_refused(reason: str) -> UpstreamError:
    return UpstreamError(
        ErrorClass.CONNECT_ERROR,
        safe_message=f"upstream address refused by egress policy ({reason})",
        provider_code="egress_refused",
        request_sent=False,
    )


_default_guard = EgressGuard()


def default_egress_guard() -> EgressGuard:
    """The process-wide guard used when an adapter is created without one."""
    return _default_guard


def set_default_egress_guard(guard: EgressGuard) -> None:
    """Replace the process-wide guard (tests use a fake resolver; never disable it in production)."""
    global _default_guard
    _default_guard = guard


def _non_empty(value: Any) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def chunk_has_output(chunk: ChatCompletionChunk) -> bool:
    """Whether forwarding this chunk shows the client anything.

    Output = content, refusal, a tool call, a finish reason, logprobs, a usage-only chunk, or **any other
    non-empty delta field** (``reasoning_content``, ``reasoning``, ... from reasoning models, review N1).
    Only role-only / empty deltas are content-free.
    """
    if not chunk.choices:
        return chunk.usage is not None
    for ch in chunk.choices:
        d = ch.delta
        if d.content or d.refusal or d.tool_calls or ch.finish_reason is not None or _non_empty(ch.logprobs):
            return True
        if any(_non_empty(v) for v in (d.model_extra or {}).values()):
            return True
    return False


class BaseSSEStream(ABC):
    """Generic SSE streaming attempt (see ``providers.base.AdapterStream`` for the usage contract).

    Commit semantics (review H8): content-free chunks (e.g. the leading ``{"role": "assistant",
    "content": ""}`` chunk, or an Anthropic ``message_start``) are **never yielded on their own**; the role
    is merged into the first chunk with output. Therefore every yielded chunk carries output, and
    ``has_output`` (== at least one chunk yielded) is exactly "the client may have seen output": callers
    pass ``committed_stream=stream.has_output`` (after forwarding) to the fallback policy. Any failure
    after output was yielded is reported as ``stream_interrupted``; before that, with its own class.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        request: httpx.Request,
        areq: AdapterRequest,
        classify: ErrorClassifier,
        adjustments: tuple[str, ...] = (),
        precheck: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._precheck = precheck
        self._client = client
        self._request = request
        self._areq = areq
        self._classify = classify
        self.adjustments = adjustments
        self._response: httpx.Response | None = None
        self._iter: AsyncIterator[bytes] | None = None
        self._decoder = SSEDecoder()
        self._pending: deque[ChatCompletionChunk] = deque()
        self._done = False
        self._closed = False
        self._yielded = 0
        self._t0 = 0.0
        self._first_byte_at: float | None = None
        self._output_chars = 0
        self._stash: ChatCompletionChunk | None = None
        self._queued_output = False
        self.summary: StreamSummary | None = None
        self.rate_limit: RateLimitInfo | None = None
        self.http_status: int | None = None

    # -- subclass hooks ------------------------------------------------------------------------------

    @abstractmethod
    def _handle_event(self, event: SSEEvent) -> list[ChatCompletionChunk]:
        """Translate one SSE event into zero or more chunks; raise ``UpstreamError`` on failure."""

    @abstractmethod
    def _is_complete(self) -> bool:
        """True once a terminal event was seen (``[DONE]`` / ``message_stop``)."""

    @abstractmethod
    def _finish_reason(self) -> str | None: ...

    @abstractmethod
    def _observed_usage(self) -> UsageReport | None: ...

    def _final_chunks(self, usage: UsageReport) -> list[ChatCompletionChunk]:
        """Chunks to emit after the terminal event (e.g. a synthesized usage chunk)."""
        return []

    def _eof_is_complete(self) -> bool:
        """Whether EOF without a terminal event is still a complete stream (lenient providers)."""
        return False

    # -- lifecycle -----------------------------------------------------------------------------------

    async def __aenter__(self) -> Self:
        self._t0 = time.monotonic()
        if self._precheck is not None:
            await self._precheck()
        try:
            self._response = await self._client.send(self._request, stream=True, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise map_transport_error(exc) from None
        try:
            return await self._open_checked(self._response)
        except UpstreamError:
            await self.aclose()
            raise
        except Exception as exc:  # hostile headers/body: never leak the connection or a foreign exception
            await self.aclose()
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                safe_message=f"unparseable upstream response ({type(exc).__name__})",
                request_sent=True,
            ) from None
        except BaseException:
            await self.aclose()
            raise

    async def _open_checked(self, resp: httpx.Response) -> Self:
        self.http_status = resp.status_code
        self.rate_limit = parse_rate_limit_headers(resp.headers)
        if resp.status_code >= 300:
            body = await read_capped(resp)
            await self.aclose()
            err = self._classify(resp.status_code, body, resp.headers)
            if err.rate_limit is None:
                err.rate_limit = self.rate_limit
            raise err
        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" not in ctype:
            body = await read_capped(resp)
            await self.aclose()
            data = parse_json_bytes(body)
            if isinstance(data, dict | list) and _looks_like_error(data):
                raise self._classify(None, body, resp.headers)
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                http_status=resp.status_code,
                safe_message="expected an event stream",
                request_sent=True,
            )
        self._iter = resp.aiter_bytes()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._response is not None:
            await self._response.aclose()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def has_output(self) -> bool:
        """True once a chunk carrying output was yielded (the stream is committed once forwarded)."""
        return self._yielded > 0

    def __aiter__(self) -> Self:
        return self

    def _read_timeout(self) -> float | None:
        limits: list[float] = []
        if self._first_byte_at is None and self._areq.first_byte_timeout_s is not None:
            limits.append(self._areq.first_byte_timeout_s)
        remaining = self._areq.remaining_s()
        if remaining is not None:
            limits.append(max(remaining, 0.0))
        return min(limits) if limits else None

    async def _fail(self, err: UpstreamError) -> UpstreamError:
        await self.aclose()
        self._done = True
        return err

    async def __anext__(self) -> ChatCompletionChunk:
        while not self._pending:
            if self._done or self._iter is None:
                raise StopAsyncIteration
            if self._closed:
                raise StopAsyncIteration
            try:
                timeout = self._read_timeout()
                if timeout is not None:
                    async with asyncio.timeout(timeout):
                        data = await anext(self._iter)
                else:
                    data = await anext(self._iter)
            except StopAsyncIteration:
                await self._on_eof()
                continue
            except TimeoutError:
                committed = self._yielded > 0
                raise await self._fail(
                    UpstreamError(
                        ErrorClass.STREAM_INTERRUPTED if committed else ErrorClass.READ_TIMEOUT,
                        safe_message="timed out waiting for upstream stream data",
                        request_sent=True,
                    )
                ) from None
            except httpx.HTTPError as exc:
                raise await self._fail(
                    map_transport_error(exc, streaming_committed=self._yielded > 0)
                ) from None
            except Exception as exc:
                raise await self._fail(
                    self._malformed(f"stream read failed ({type(exc).__name__})")
                ) from None
            if self._first_byte_at is None:
                self._first_byte_at = time.monotonic()
            try:
                events = self._decoder.feed(data)
            except SSEError as exc:
                raise await self._fail(self._malformed(str(exc))) from None
            await self._process(events)
        chunk = self._pending.popleft()
        self._yielded += 1
        return chunk

    def _malformed(self, msg: str) -> UpstreamError:
        cls = ErrorClass.STREAM_INTERRUPTED if self._yielded > 0 else ErrorClass.MALFORMED_RESPONSE
        return UpstreamError(cls, safe_message=msg, request_sent=True)

    def _interrupted(self, err: UpstreamError) -> UpstreamError:
        """After output reached the consumer every failure is ``stream_interrupted`` (H5)."""
        if self._yielded == 0 or err.error_class is ErrorClass.STREAM_INTERRUPTED:
            return err
        return UpstreamError(
            ErrorClass.STREAM_INTERRUPTED,
            http_status=err.http_status,
            retry_after_s=err.retry_after_s,
            safe_message=f"{err.error_class.value} after output: {err.safe_message}",
            provider_code=err.provider_code,
            request_sent=True,
            rate_limit=err.rate_limit,
        )

    def _enqueue(self, c: ChatCompletionChunk) -> None:
        if not self._queued_output and not chunk_has_output(c):
            if self._stash is None:
                self._stash = c
            return
        if not self._queued_output and self._stash is not None and c.choices:
            role = next((ch.delta.role for ch in self._stash.choices if ch.delta.role), None)
            first = c.choices[0]
            if role and first.delta.role is None:
                first.delta.role = role
        self._queued_output = True
        self._pending.append(c)

    async def _process(self, events: list[SSEEvent]) -> None:
        for ev in events:
            if self._is_complete():
                break
            try:
                chunks = self._handle_event(ev)
            except UpstreamError as err:
                raise await self._fail(self._interrupted(err)) from None
            except Exception as exc:  # hostile payload (deep JSON, odd types): classify, never leak
                raise await self._fail(
                    self._malformed(f"unparseable stream event ({type(exc).__name__})")
                ) from None
            for c in chunks:
                self._account(c)
                self._enqueue(c)
            if self._is_complete():
                await self._complete()
                break

    def _account(self, chunk: ChatCompletionChunk) -> None:
        for ch in chunk.choices:
            d = ch.delta
            self._output_chars += len(d.content or "") + len(d.refusal or "")
            for tc in d.tool_calls or []:
                if tc.function:
                    self._output_chars += len(tc.function.arguments or "") + len(tc.function.name or "")

    async def _on_eof(self) -> None:
        try:
            events = self._decoder.close()
        except SSEError as exc:
            raise await self._fail(self._malformed(str(exc))) from None
        await self._process(events)
        if self._done:
            return
        if not self._is_complete() and not self._eof_is_complete():
            # Before any output reached the consumer this is an unavailable upstream (fallback is safe);
            # after output it is an interrupted stream (M3).
            raise await self._fail(
                UpstreamError(
                    ErrorClass.STREAM_INTERRUPTED if self._yielded > 0 else ErrorClass.UPSTREAM_UNAVAILABLE,
                    safe_message="upstream closed the stream before completion",
                    request_sent=True,
                )
            )
        await self._complete()

    async def _complete(self) -> None:
        if self._done:
            return
        if not self._queued_output and self._stash is None and self._finish_reason() is None:
            # e.g. a bare "data: [DONE]" from an overloaded load balancer: nothing was produced, so this
            # is not a successful (empty) completion; nothing reached the client, so it falls back (N8).
            raise await self._fail(
                UpstreamError(
                    ErrorClass.UPSTREAM_UNAVAILABLE,
                    safe_message="upstream stream ended without producing any output",
                    request_sent=True,
                )
            )
        usage = self._observed_usage()
        if usage is None:
            usage = estimate_usage(estimate_request_input_tokens(self._areq.request), self._output_chars)
        if not self._queued_output and self._stash is not None:
            self._pending.append(self._stash)  # a successful but empty stream still yields its role chunk
            self._queued_output = True
        for c in self._final_chunks(usage):
            self._pending.append(c)
        now = time.monotonic()
        self.summary = StreamSummary(
            usage=usage,
            finish_reason=self._finish_reason(),
            rate_limit=self.rate_limit,
            first_byte_ms=(self._first_byte_at - self._t0) * 1000 if self._first_byte_at else None,
            latency_ms=(now - self._t0) * 1000,
            chunks=self._yielded + len(self._pending),
            adjustments=self.adjustments,
        )
        self._done = True
        await self.aclose()


def _looks_like_error(data: Any) -> bool:
    if isinstance(data, list) and data:
        data = data[0]
    return isinstance(data, dict) and ("error" in data or data.get("type") == "error")


def observed_usage(prompt: int, completion: int, total: int | None = None) -> UsageReport:
    return UsageReport(
        prompt, completion, total if total is not None else prompt + completion, UsageConfidence.OBSERVED
    )
