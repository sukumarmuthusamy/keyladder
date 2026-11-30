"""Native Anthropic Messages adapter (``adapter_type: anthropic``).

Translates the internal OpenAI-shaped request to ``POST {base_url}/messages`` with ``x-api-key`` and
``anthropic-version`` headers, and translates responses/streams back to the internal shape.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from keyladder.protocol.anthropic_messages import (
    ANTHROPIC_VERSION,
    AnthropicStreamError,
    AnthropicToOpenAIStream,
    anthropic_response_to_internal,
    internal_to_anthropic_request,
    parse_stream_event,
)
from keyladder.protocol.errors import ProtocolError, TranslationError
from keyladder.protocol.openai_chat import ChatCompletionChunk, Usage, estimate_request_input_tokens
from keyladder.protocol.sse import SSEEvent
from keyladder.providers.base import (
    AdapterRequest,
    AdapterResult,
    AuthScheme,
    CredentialCheck,
    ErrorClass,
    ProviderProfile,
    Secret,
    UpstreamError,
    UpstreamModelInfo,
    UsageReport,
    build_upstream_headers,
    estimate_usage,
    parse_rate_limit_headers,
    parse_retry_after,
)
from keyladder.providers.http import (
    MAX_RESPONSE_BODY_BYTES,
    BaseSSEStream,
    EgressGuard,
    compute_timeout,
    default_egress_guard,
    map_transport_error,
    observed_usage,
    parse_json_bytes,
    read_capped,
    send_bounded,
)
from keyladder.providers.openai_compat import _CONTEXT_WORDS, apply_param_policy

_TYPE_MAP: dict[str, ErrorClass] = {
    "invalid_request_error": ErrorClass.INVALID_REQUEST,
    "authentication_error": ErrorClass.AUTH_FAILED,
    "permission_error": ErrorClass.PERMISSION_DENIED,
    "not_found_error": ErrorClass.MODEL_NOT_FOUND,
    "request_too_large": ErrorClass.CONTEXT_TOO_LONG,
    "rate_limit_error": ErrorClass.RATE_LIMITED,
    "billing_error": ErrorClass.QUOTA_EXHAUSTED,
    "api_error": ErrorClass.UPSTREAM_UNAVAILABLE,
    "overloaded_error": ErrorClass.UPSTREAM_UNAVAILABLE,
    "timeout_error": ErrorClass.UPSTREAM_UNAVAILABLE,
}
_STATUS_MAP: dict[int, ErrorClass] = {
    400: ErrorClass.INVALID_REQUEST,
    401: ErrorClass.AUTH_FAILED,
    402: ErrorClass.QUOTA_EXHAUSTED,
    403: ErrorClass.PERMISSION_DENIED,
    404: ErrorClass.MODEL_NOT_FOUND,
    413: ErrorClass.CONTEXT_TOO_LONG,
    429: ErrorClass.RATE_LIMITED,
}

_AUTHORITATIVE_STATUS = frozenset({401, 402, 403, 413, 429})


def classify_anthropic_error(
    status: int | None,
    body: bytes,
    headers: Mapping[str, str],
    *,
    secrets: tuple[str | Secret, ...] = (),
    error_type: str | None = None,
    message: str | None = None,
) -> UpstreamError:
    """Map an Anthropic error (HTTP body ``{"type":"error","error":{"type","message"}}`` or a stream
    ``error`` event) to an ``ErrorClass``. Low credit balance (a 400 ``invalid_request_error``) is mapped
    to ``quota_exhausted``; "prompt is too long" to ``context_too_long``."""
    if error_type is None:
        data = parse_json_bytes(body)
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            error_type = str(err.get("type") or "")
            message = str(err.get("message") or "")
        else:
            message = body[:300].decode("utf-8", "replace")
    msg = message or ""
    low = msg.lower()
    rate = parse_rate_limit_headers(headers)
    retry_after = rate.retry_after_s if rate else parse_retry_after(headers.get("retry-after"))
    if status is not None and 300 <= status < 400:
        cls = ErrorClass.UPSTREAM_UNAVAILABLE
        msg = "upstream answered with a redirect; redirects are never followed"
    elif status is not None and status in _AUTHORITATIVE_STATUS:
        # These statuses are unambiguous; trust them over a (possibly proxy-rewritten) error type.
        cls = _STATUS_MAP[status]
    elif status is not None and status >= 500:
        cls = ErrorClass.UPSTREAM_UNAVAILABLE  # a 5xx is never the client's fault, whatever the type says
    elif error_type and error_type in _TYPE_MAP:
        cls = _TYPE_MAP[error_type]
    elif status is not None and status in _STATUS_MAP:
        cls = _STATUS_MAP[status]
    elif status is None or status >= 500:
        cls = ErrorClass.UPSTREAM_UNAVAILABLE
    else:
        cls = ErrorClass.INVALID_REQUEST
    if cls is ErrorClass.INVALID_REQUEST:
        # Only Anthropic's own message *prefix* may escalate a 400 to a credential cooldown: echoed client
        # text sits inside the message, never at its start (review H4).
        if low.startswith(("your credit balance is too low", "your account has insufficient")):
            cls = ErrorClass.QUOTA_EXHAUSTED
        elif any(w in low for w in _CONTEXT_WORDS):
            cls = ErrorClass.CONTEXT_TOO_LONG
    return UpstreamError(
        cls,
        http_status=status,
        retry_after_s=retry_after,
        safe_message=msg or f"HTTP {status}",
        provider_code=error_type or None,
        request_sent=True,
        rate_limit=rate,
        secrets=secrets,
    )


def _join(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + "/" + path.lstrip("/")


class AnthropicStream(BaseSSEStream):
    def __init__(
        self,
        client: httpx.AsyncClient,
        request: httpx.Request,
        areq: AdapterRequest,
        adjustments: tuple[str, ...],
        secrets: tuple[str | Secret, ...],
        precheck: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(
            client,
            request,
            areq,
            lambda s, b, h: classify_anthropic_error(s, b, h, secrets=secrets),
            adjustments,
            precheck=precheck,
        )
        self._tr = AnthropicToOpenAIStream(model=areq.upstream_model)
        self._secrets = secrets
        self._wants_usage = areq.request.wants_stream_usage

    def _handle_event(self, event: SSEEvent) -> list[ChatCompletionChunk]:
        try:
            parsed = parse_stream_event(event)
            chunks = self._tr.feed(parsed)
        except AnthropicStreamError as exc:
            raise classify_anthropic_error(
                None, b"", {}, secrets=self._secrets, error_type=exc.error_type, message=exc.message
            ) from None
        except TranslationError as exc:
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE, safe_message=exc.message, request_sent=True
            ) from None
        if not self._wants_usage:
            chunks = [c for c in chunks if c.choices]
        return chunks

    def _is_complete(self) -> bool:
        return self._tr.done

    def _finish_reason(self) -> str | None:
        return self._tr.finish_reason

    def _observed_usage(self) -> UsageReport | None:
        if not self._tr.started:
            return None
        u: Usage = self._tr.usage
        return observed_usage(u.prompt_tokens, u.completion_tokens, u.total_tokens)


def _wrapped(secret: str | Secret | None) -> tuple[Secret, ...]:
    w = Secret.wrap(secret)
    return (w,) if w else ()


class AnthropicAdapter:
    def __init__(
        self, profile: ProviderProfile, client: httpx.AsyncClient, *, egress: EgressGuard | None = None
    ) -> None:
        self.profile = profile
        self._client = client
        self._egress = egress

    async def _check_egress(self, base_url: str, allow_local: bool) -> None:
        guard = self._egress or default_egress_guard()
        await guard.check(base_url, allow_local=self.profile.is_local or allow_local)

    def _headers(
        self, secret: str | Secret | None, extra: Mapping[str, str] | None, *, stream: bool = False
    ) -> httpx.Headers:
        return build_upstream_headers(
            base={
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if stream else "application/json",
                "anthropic-version": ANTHROPIC_VERSION,
            },
            profile_headers=[self.profile.quirks.extra_headers],
            caller_headers=extra,
            auth=AuthScheme(kind="header", header_name="x-api-key", prefix=""),
            secret=secret,
            allowed_caller=self.profile.quirks.allowed_caller_headers,
        )

    def _get_headers(self, secret: Secret | None, extra: Mapping[str, str] | None) -> httpx.Headers:
        headers = self._headers(secret, extra)
        headers.pop("Content-Type", None)
        return headers

    def _build(self, req: AdapterRequest, *, stream: bool) -> tuple[httpx.Request, list[str]]:
        internal, adjustments = apply_param_policy(req.request, self.profile)
        default_max = self.profile.quirks.default_max_tokens
        if req.model_max_output_tokens:
            default_max = min(default_max, req.model_max_output_tokens)
        if req.max_output_tokens is not None:
            default_max = req.max_output_tokens  # the paid reservation's ceiling (review M10)
        internal = internal.model_copy(update={"stream": stream or None}).with_passthrough(
            internal.passthrough
        )
        try:
            body, more = internal_to_anthropic_request(
                internal,
                upstream_model=f"{self.profile.quirks.model_prefix}{req.upstream_model}",
                default_max_tokens=default_max,
            )
        except ProtocolError as exc:
            raise UpstreamError(
                ErrorClass.INVALID_REQUEST,
                safe_message=exc.message,
                provider_code="unsupported_by_adapter",
                request_sent=False,
            ) from None
        for key in internal.passthrough:
            if key != "top_k":
                more.append(f"dropped_passthrough:{key}")
        adjustments.extend(more)
        timeout = compute_timeout(req.connect_timeout_s, req.read_timeout_s, req.remaining_s())
        http_req = self._client.build_request(
            "POST",
            _join(req.base_url, "/messages"),
            content=json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode(),
            headers=self._headers(req.secret, req.extra_headers, stream=stream),
            timeout=timeout,
        )
        return http_req, adjustments

    async def chat(self, req: AdapterRequest) -> AdapterResult:
        """Non-streaming attempt. Only ``UpstreamError`` ever escapes (hostile bodies/headers included)."""
        try:
            return await self._chat(req)
        except UpstreamError:
            raise
        except Exception as exc:
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                safe_message=f"unparseable upstream response ({type(exc).__name__})",
                request_sent=True,
            ) from None

    async def _chat(self, req: AdapterRequest) -> AdapterResult:
        http_req, adjustments = self._build(req, stream=False)
        await self._check_egress(req.base_url, req.allow_local)
        t0 = time.monotonic()
        try:
            resp = await self._client.send(http_req, stream=True, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise map_transport_error(exc) from None
        try:
            rate = parse_rate_limit_headers(resp.headers)
            if resp.status_code >= 300:
                raise classify_anthropic_error(
                    resp.status_code, await read_capped(resp), resp.headers, secrets=_wrapped(req.secret)
                )
            try:
                body = await read_capped(resp, MAX_RESPONSE_BODY_BYTES, swallow=False)
            except httpx.HTTPError as exc:
                raise map_transport_error(exc) from None
        finally:
            await resp.aclose()
        data = parse_json_bytes(body)
        if isinstance(data, dict) and data.get("type") == "error":
            raise classify_anthropic_error(None, body, resp.headers, secrets=_wrapped(req.secret))
        try:
            completion = anthropic_response_to_internal(data)
        except TranslationError as exc:
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                http_status=resp.status_code,
                safe_message=exc.message,
                request_sent=True,
            ) from None
        u = completion.usage
        usage = (
            observed_usage(u.prompt_tokens, u.completion_tokens, u.total_tokens)
            if u is not None
            else estimate_usage(
                estimate_request_input_tokens(req.request), len(completion.choices[0].message.content or "")
            )
        )
        return AdapterResult(
            response=completion,
            usage=usage,
            rate_limit=rate,
            latency_ms=(time.monotonic() - t0) * 1000,
            http_status=resp.status_code,
            adjustments=tuple(dict.fromkeys(adjustments)),
        )

    def chat_stream(self, req: AdapterRequest) -> AnthropicStream:
        http_req, adjustments = self._build(req, stream=True)
        return AnthropicStream(
            self._client,
            http_req,
            req,
            tuple(adjustments),
            _wrapped(req.secret),
            precheck=lambda: self._check_egress(req.base_url, req.allow_local),
        )

    async def list_models(
        self,
        *,
        secret: str | Secret | None,
        base_url: str,
        extra_headers: Mapping[str, str] | None = None,
        allow_local: bool = False,
    ) -> list[UpstreamModelInfo]:
        secret = Secret.wrap(secret)  # never keep the raw value in this frame (N2)
        await self._check_egress(base_url, allow_local)
        out: list[UpstreamModelInfo] = []
        after: str | None = None
        for _page in range(20):  # hard cap on pagination
            params: dict[str, Any] = {"limit": 1000}
            if after:
                params["after_id"] = after
            request = self._client.build_request(
                "GET",
                _join(base_url, "/models"),
                params=params,
                headers=self._get_headers(secret, extra_headers),
                timeout=httpx.Timeout(20.0, connect=10.0),
            )
            resp, body = await send_bounded(self._client, request)
            if resp.status_code >= 300:
                raise classify_anthropic_error(
                    resp.status_code, body[:65536], resp.headers, secrets=_wrapped(secret)
                )
            data = parse_json_bytes(body)
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                raise UpstreamError(
                    ErrorClass.MALFORMED_RESPONSE, safe_message="models response has no data list"
                )
            for item in data["data"]:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    name = item.get("display_name")
                    out.append(
                        UpstreamModelInfo(
                            id=self.profile.quirks.listed_model_id(item["id"]),
                            display_name=name if isinstance(name, str) else None,
                        )
                    )
            if not data.get("has_more") or not isinstance(data.get("last_id"), str):
                break
            after = data["last_id"]
        return out

    async def check_credential(
        self,
        *,
        secret: str | Secret | None,
        base_url: str,
        extra_headers: Mapping[str, str] | None = None,
        allow_local: bool = False,
    ) -> CredentialCheck:
        secret = Secret.wrap(secret)
        try:
            models = await self.list_models(
                secret=secret, base_url=base_url, extra_headers=extra_headers, allow_local=allow_local
            )
        except UpstreamError as err:
            return CredentialCheck(
                ok=False,
                error_class=err.error_class,
                safe_message=err.safe_message,
                http_status=err.http_status,
            )
        return CredentialCheck(ok=True, model_count=len(models), http_status=200)
