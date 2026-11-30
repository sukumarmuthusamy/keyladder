"""Generic OpenAI-compatible adapter, driven by ``ProviderProfile`` quirks.

Used for every provider whose catalog ``adapter_type`` is ``openai_compat`` (and for ``mock``).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import time as time_of_day
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import ValidationError

from keyladder.protocol.errors import ProtocolError
from keyladder.protocol.openai_chat import (
    FINISH_REASON_ALIASES,
    MISSING_TOOL_INDEX,
    AssistantMessage,
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionRequest,
    DeveloperMessage,
    EmbeddingsResponse,
    SystemMessage,
    ToolCallIndexer,
    Usage,
    UserMessage,
    estimate_request_input_tokens,
    request_to_upstream_body,
)
from keyladder.protocol.sse import SSEEvent
from keyladder.providers.base import (
    AdapterRequest,
    AdapterResult,
    CredentialCheck,
    EmbeddingsAdapterRequest,
    EmbeddingsResult,
    ErrorClass,
    ErrorRule,
    ProviderProfile,
    Secret,
    UpstreamError,
    UpstreamModelInfo,
    UsageConfidence,
    UsageReport,
    build_upstream_headers,
    estimate_usage,
    join_profile_path,
    parse_rate_limit_headers,
    parse_retry_after,
)
from keyladder.providers.http import (
    MAX_RESPONSE_BODY_BYTES,
    BaseSSEStream,
    EgressGuard,
    ErrorClassifier,
    compute_timeout,
    default_egress_guard,
    map_transport_error,
    observed_usage,
    parse_json_bytes,
    read_capped,
    send_bounded,
)


class UnsupportedByProfile(UpstreamError):
    """The request uses a parameter this provider profile rejects. Raised *before* dispatch.

    Error class is ``invalid_request`` (no fallback per the policy table) but the integration layer may
    treat it as a pre-dispatch skip of this candidate: nothing was sent (``request_sent=False``) and the
    same request can be valid on another provider.
    """

    def __init__(self, param: str, profile_slug: str) -> None:
        super().__init__(
            ErrorClass.INVALID_REQUEST,
            safe_message=f"parameter '{param}' is not supported by provider '{profile_slug}'",
            provider_code="unsupported_by_profile",
            request_sent=False,
        )
        self.param = param


# --------------------------------------------------------------------------------------------------------
# Error classification
# --------------------------------------------------------------------------------------------------------

_CONTEXT_WORDS = (
    "context_length_exceeded",
    "context length",
    "context window",
    "maximum context",
    "too many tokens",
    "prompt is too long",
    "reduce the length",
    "input is too long",
    "token limit",
    "string_above_max_length",
    "exceeds the maximum number of tokens",
    "input token count",
)
_FILTER_PREFIXES = ("content_filter", "content_policy_violation", "flagged", "moderation")
_STRUCTURED_AUTH = frozenset(
    {"invalid_api_key", "api_key_invalid", "invalid_authentication", "unauthenticated"}
)
_STRUCTURED_MODEL = frozenset({"model_not_found", "not_found_error"})
_STRUCTURED_CONTEXT = frozenset({"context_length_exceeded", "string_above_max_length"})
_DAILY_WORDS = ("per day", "perday", "per_day", "daily", "requests per day", "tokens per day")
_MINUTE_WORDS = (
    "per minute",
    "perminute",
    "per_minute",
    "requests per min",
    "tokens per min",
    "(rpm)",
    "(tpm)",
)
_QUOTA_WORDS = ("insufficient_quota", "quota", "billing", "credit", "insufficient", "payment", "balance")
_RETRY_IN = re.compile(r"(?i)retry (?:in|after) (\d+(?:\.\d+)?)\s*(ms|s|seconds?)?")
_DURATION_S = re.compile(r"^(\d+(?:\.\d+)?)s$")


@dataclass(frozen=True)
class ErrorInfo:
    """Structured fields extracted from an upstream error body."""

    message: str
    code: str | None
    #: structured machine codes: ``error.code``, ``error.type``, ``error.status`` and Google
    #: ``details[].reason`` values (lower-case). Never derived from free text.
    codes: frozenset[str]
    #: Google ``QuotaFailure.violations[].quotaId`` / ``quotaMetric`` values.
    quota_ids: tuple[str, ...]
    retry_delay_s: float | None
    moderation: bool


_MODEL_GONE_WORDS = ("not found", "not exist", "unknown", "no longer available", "decommissioned")


def extract_error_info(data: Any, body: bytes) -> ErrorInfo:
    """Parse OpenAI, OpenRouter and Google (Gemini) error shapes into ``ErrorInfo``."""
    if isinstance(data, list) and data:
        data = data[0]
    message, code = "", None
    codes: set[str] = set()
    quota_ids: list[str] = []
    retry_delay: float | None = None
    moderation = False
    if isinstance(data, dict):
        err = data.get("error", data)
        if isinstance(err, str):
            message = err
        elif isinstance(err, dict):
            message = str(err.get("message") or data.get("message") or "")
            for key in ("code", "type", "status"):
                v = err.get(key)
                if isinstance(v, str | int) and not isinstance(v, bool):
                    codes.add(str(v).lower())
                    code = code or str(v)
            meta = err.get("metadata")
            if isinstance(meta, dict) and isinstance(meta.get("reasons"), list) and meta["reasons"]:
                moderation = True  # OpenRouter moderation (metadata.reasons / flagged_input)
            details = err.get("details")
            if isinstance(details, list):
                for d in details:
                    if not isinstance(d, dict):
                        continue
                    if isinstance(d.get("reason"), str):
                        codes.add(d["reason"].lower())
                    for v in d.get("violations") or []:
                        if isinstance(v, dict):
                            quota_ids.extend(
                                str(v[k]) for k in ("quotaId", "quotaMetric") if isinstance(v.get(k), str)
                            )
                    rd = d.get("retryDelay")
                    if isinstance(rd, str) and (m := _DURATION_S.match(rd)):
                        retry_delay = min(float(m.group(1)), 86400.0)
    elif data is None:
        message = body[:500].decode("utf-8", "replace")
    return ErrorInfo(message, code, frozenset(codes), tuple(quota_ids), retry_delay, moderation)


def _retry_hint_s(text: str) -> float | None:
    m = _RETRY_IN.search(text)
    if not m:
        return None
    value = float(m.group(1))
    if m.group(2) == "ms":
        value /= 1000
    return min(value, 3600.0)


def seconds_until_local_midnight(tz_name: str, now: datetime | None = None) -> float | None:
    """Seconds until the next midnight in ``tz_name`` (when provider daily quotas reset)."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    local = (now or datetime.now(UTC)).astimezone(tz)
    nxt = datetime.combine(local.date() + timedelta(days=1), time_of_day(0), tzinfo=tz)
    return max((nxt - local).total_seconds(), 0.0)


def classify_openai_error(
    status: int | None,
    body: bytes,
    headers: Mapping[str, str],
    *,
    secrets: tuple[str | Secret, ...] = (),
    upstream_model: str | None = None,
    quota_reset_tz: str | None = None,
    rules: tuple[ErrorRule, ...] = (),
    now: datetime | None = None,
) -> UpstreamError:
    """Classify an OpenAI-compatible error response (``status=None``: an in-stream error object).

    Classes that quarantine a credential or disable a deployment (``auth_failed``, ``permission_denied``,
    ``model_not_found``) are only produced from authoritative signals: HTTP 401/403/404 or structured
    machine codes, never from free-text substrings of a 400 body (which can echo client input). Moderation
    responses (``flagged``/``moderation`` or OpenRouter ``metadata.reasons``) are ``content_filtered``
    even when sent as HTTP 403. A 404 is ``model_not_found`` only when it names the model (structured
    code, the upstream model id, or model-not-found / "no longer available" wording); OpenRouter's
    "No endpoints found that support ..." is ``invalid_request``; other 404s are ``upstream_unavailable``
    (misrouted endpoint).

    429: structured ``insufficient_quota`` or a daily quota id/wording -> ``quota_exhausted`` (cooldown
    until local midnight in ``quota_reset_tz`` when known); per-minute quota id/wording or a retry hint of
    300 s or less -> ``rate_limited``; other quota/billing wording -> ``quota_exhausted``; else rate limited.
    """
    data = parse_json_bytes(body)
    info = extract_error_info(data, body)
    message = info.message
    low = message.lower()
    codes = info.codes
    quota_text = " ".join(info.quota_ids).lower()
    rate = parse_rate_limit_headers(headers)
    retry_after = rate.retry_after_s if rate else parse_retry_after(headers.get("retry-after"))
    if retry_after is None:
        retry_after = info.retry_delay_s if info.retry_delay_s is not None else _retry_hint_s(message)

    def err(cls: ErrorClass, *, retry: float | None = None) -> UpstreamError:
        return UpstreamError(
            cls,
            http_status=status,
            retry_after_s=retry_after if retry is None else retry,
            safe_message=message or f"HTTP {status}",
            provider_code=info.code,
            request_sent=True,
            rate_limit=rate,
            secrets=secrets,
        )

    def has(words: tuple[str, ...], text: str = low) -> bool:
        return any(w in text for w in words)

    haystack = f"{low} {' '.join(sorted(codes))}"
    for rule in rules:
        if (rule.status is None or rule.status == (status or 0)) and rule.contains.lower() in haystack:
            return err(rule.error_class)

    if status is not None and 300 <= status < 400:
        return UpstreamError(
            ErrorClass.UPSTREAM_UNAVAILABLE,
            http_status=status,
            safe_message="upstream answered with a redirect; redirects are never followed",
            request_sent=True,
        )
    moderation = (
        info.moderation
        or has(_FILTER_PREFIXES)
        or bool(codes & {"content_filter", "content_policy_violation"})
    )
    if status == 401:
        return err(ErrorClass.AUTH_FAILED)
    if status in (400, 403, None) and codes & _STRUCTURED_AUTH:
        return err(ErrorClass.AUTH_FAILED)
    if status in (400, 403, 422, None) and moderation:
        return err(ErrorClass.CONTENT_FILTERED)
    if status == 402:
        return err(ErrorClass.QUOTA_EXHAUSTED)
    if status == 403:
        return err(ErrorClass.PERMISSION_DENIED)
    if status == 404:
        if "no endpoints found" in low:
            return err(ErrorClass.INVALID_REQUEST)
        names_model = upstream_model is not None and upstream_model.lower() in low
        # "no longer available (to new users)": Gemini's answer for a model retired for new projects
        # (live 2026-11-30, a 404 with google.rpc status NOT_FOUND).
        model_wording = "model" in low and has(_MODEL_GONE_WORDS)
        if codes & _STRUCTURED_MODEL or names_model or model_wording:
            return err(ErrorClass.MODEL_NOT_FOUND)
        return err(ErrorClass.UPSTREAM_UNAVAILABLE)
    # In-stream / 200-with-error objects (status None) carry no authoritative status, and their message can
    # relay client text: only structured codes may escalate them to rate/quota classes (review N3).
    text_ok = status is not None
    if status is None and codes & {"insufficient_quota", "402"}:
        return err(ErrorClass.QUOTA_EXHAUSTED)
    if status == 429 or (status is None and codes & {"rate_limit_exceeded", "429"}):
        daily = "perday" in quota_text or (text_ok and has(_DAILY_WORDS))
        if "insufficient_quota" in codes or daily:
            reset = seconds_until_local_midnight(quota_reset_tz, now) if (daily and quota_reset_tz) else None
            return err(ErrorClass.QUOTA_EXHAUSTED, retry=reset)
        if (
            "perminute" in quota_text
            or (text_ok and has(_MINUTE_WORDS))
            or (retry_after is not None and retry_after <= 300)
        ):
            return err(ErrorClass.RATE_LIMITED)
        if text_ok and has(_QUOTA_WORDS):
            return err(ErrorClass.QUOTA_EXHAUSTED)
        return err(ErrorClass.RATE_LIMITED)
    if status == 413:
        return err(ErrorClass.CONTEXT_TOO_LONG)
    if status is not None and (status >= 500 or status == 408):
        return err(ErrorClass.UPSTREAM_UNAVAILABLE)
    # 400 / 422 / other 4xx / in-stream errors: free text may only pick non-escalating classes.
    if codes & _STRUCTURED_CONTEXT or has(_CONTEXT_WORDS):
        return err(ErrorClass.CONTEXT_TOO_LONG)
    if status is not None and codes & _STRUCTURED_MODEL:
        return err(ErrorClass.MODEL_NOT_FOUND)
    if status is None:
        return err(ErrorClass.UPSTREAM_UNAVAILABLE)
    return err(ErrorClass.INVALID_REQUEST)


# --------------------------------------------------------------------------------------------------------
# Request building
# --------------------------------------------------------------------------------------------------------


def apply_param_policy(
    req: ChatCompletionRequest, profile: ProviderProfile
) -> tuple[ChatCompletionRequest, list[str]]:
    """Reject (``reject_params``) or drop (``drop_params``) fields the profile does not support.

    Returns ``(request, adjustments)``; the input request is never mutated.
    """
    quirks = profile.quirks
    adjustments: list[str] = []
    updates: dict[str, Any] = {}
    strip_names = False
    for name in sorted(quirks.reject_params | quirks.drop_params):
        reject = name in quirks.reject_params
        if name == "messages[].name":
            if not any(isinstance(m, _NAMED) and m.name for m in req.messages):
                continue
            if reject:
                raise UnsupportedByProfile(name, profile.slug)
            strip_names = True
            adjustments.append(f"dropped:{name}")
            continue
        if name not in ChatCompletionRequest.model_fields or getattr(req, name) is None:
            continue
        if reject:
            raise UnsupportedByProfile(name, profile.slug)
        updates[name] = None
        adjustments.append(f"dropped:{name}")
    if not updates and not strip_names:
        return req, adjustments
    out = req.model_copy(update=updates, deep=True).with_passthrough(req.passthrough)
    if strip_names:
        for m in out.messages:
            if isinstance(m, _NAMED):
                m.name = None
    return out, adjustments


_NAMED = (SystemMessage, DeveloperMessage, UserMessage, AssistantMessage)


def build_chat_body(
    req: ChatCompletionRequest,
    profile: ProviderProfile,
    upstream_model: str,
    *,
    stream: bool,
    max_output_tokens: int | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Upstream JSON body. ``max_output_tokens`` (paid candidates) is sent as ``max_tokens`` (then renamed
    per profile) when the client set no maximum, so the admission cost ceiling is an upper bound."""
    req, adjustments = apply_param_policy(req, profile)
    quirks = profile.quirks
    body = request_to_upstream_body(req)
    body["model"] = f"{quirks.model_prefix}{upstream_model}"
    if max_output_tokens is not None and req.effective_max_output() is None:
        body["max_tokens"] = max_output_tokens
        adjustments.append(f"enforced_max_tokens:{max_output_tokens}")
    for key, value in req.passthrough.items():
        if key in quirks.passthrough_params:
            body[key] = value
        else:
            adjustments.append(f"dropped_passthrough:{key}")
    body.pop("stream", None)
    body.pop("stream_options", None)
    if stream:
        body["stream"] = True
        if quirks.supports_stream_usage:
            body["stream_options"] = {"include_usage": True}
        else:
            adjustments.append("stream_usage_unsupported:estimated")
    for src, dst in quirks.rename_params.items():
        if src in body:
            value = body.pop(src)
            if dst not in body:
                body[dst] = value
            adjustments.append(f"renamed:{src}->{dst}")
    return body, adjustments


def _normalize_raw_choices(raw: Any, adjustments: list[str], *, chunk: bool) -> None:
    """Normalize common provider deviations in place before strict validation."""
    if not isinstance(raw, dict):
        return
    choices = raw.get("choices")
    if not isinstance(choices, list):
        return
    for pos, ch in enumerate(choices):
        if not isinstance(ch, dict):
            continue
        ch.setdefault("index", pos)
        fr = ch.get("finish_reason")
        if isinstance(fr, str):
            if fr.lower() == "error":
                # OpenRouter-style failure marker: never a successful completion.
                raise UpstreamError(
                    ErrorClass.UPSTREAM_UNAVAILABLE,
                    safe_message="upstream reported finish_reason=error",
                    provider_code="finish_reason_error",
                    request_sent=True,
                )
            norm = FINISH_REASON_ALIASES.get(fr.lower())
            if norm is None:
                # Unknown reason: do not claim a normal stop; record it and leave the reason unset.
                adjustments.append(f"finish_reason_unknown:{fr[:32]}")
                ch["finish_reason"] = None
            else:
                if norm != fr:
                    adjustments.append(f"finish_reason_normalized:{fr[:32]}")
                ch["finish_reason"] = norm
        body = ch.get("delta") if chunk else ch.get("message")
        if chunk and body is None:
            ch["delta"] = {}
            continue
        if isinstance(body, dict):
            if body.get("role") in ("", None):
                body.pop("role", None)
            calls = body.get("tool_calls")
            if isinstance(calls, list):
                for tc in calls:
                    if isinstance(tc, dict):
                        if chunk:
                            # resolved with stream-level state by ToolCallIndexer (review M4)
                            if not isinstance(tc.get("index"), int):
                                tc["index"] = MISSING_TOOL_INDEX
                        elif tc.get("type") is None:
                            tc["type"] = "function"
                if not calls:
                    body.pop("tool_calls")


def _property(item: Mapping[str, Any], name: str) -> int | None:
    """A numeric entry of a Cloudflare-style ``properties: [{property_id, value}]`` list, if present."""
    props = item.get("properties")
    if not isinstance(props, list):
        return None
    for prop in props:
        if isinstance(prop, dict) and prop.get("property_id") == name:
            value = prop.get("value")
            if isinstance(value, str) and value.isdigit():
                return int(value)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _join_url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + "/" + path.lstrip("/")


# --------------------------------------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------------------------------------


class OpenAICompatStream(BaseSSEStream):
    def __init__(
        self,
        client: httpx.AsyncClient,
        request: httpx.Request,
        areq: AdapterRequest,
        adjustments: tuple[str, ...],
        secrets: tuple[str | Secret, ...],
        classifier: ErrorClassifier | None = None,
        precheck: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        classify: ErrorClassifier = classifier or (
            lambda s, b, h: classify_openai_error(
                s, b, h, secrets=secrets, upstream_model=areq.upstream_model
            )
        )
        super().__init__(client, request, areq, classify, adjustments, precheck=precheck)
        self._done_seen = False
        self._finish: str | None = None
        self._usage: Usage | None = None
        self._usage_forwarded = False
        self._wants_usage = areq.request.wants_stream_usage
        self._extra_adjustments: list[str] = []
        self._secrets = secrets
        self._last_id = "chatcmpl-keyladder"
        self._indexer = ToolCallIndexer()
        self._model = areq.upstream_model

    def _handle_event(self, event: SSEEvent) -> list[ChatCompletionChunk]:
        if event.is_done:
            self._done_seen = True
            return []
        try:
            raw = json.loads(event.data)
        except ValueError:
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                safe_message="stream event is not valid JSON",
                request_sent=True,
            ) from None
        if isinstance(raw, dict) and raw.get("error"):
            # An error object is a failure even when the chunk also carries choices (OpenRouter
            # mid-stream errors arrive as {"error": {...}, "choices": [{"finish_reason": "error"}]}).
            raise self._classify(None, event.data.encode(), {})
        _normalize_raw_choices(raw, self._extra_adjustments, chunk=True)
        try:
            chunk = ChatCompletionChunk.model_validate(raw)
        except ValidationError:
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                safe_message="stream chunk has an unexpected shape",
                request_sent=True,
            ) from None
        for ch in chunk.choices:
            if ch.delta.tool_calls:
                ch.delta.tool_calls = self._indexer.normalize(ch.delta.tool_calls)
        self._last_id = chunk.id
        self._model = chunk.model or self._model
        for ch in chunk.choices:
            if ch.finish_reason is not None and ch.index == 0:
                self._finish = ch.finish_reason
        if chunk.usage is not None:
            self._usage = chunk.usage
            if self._wants_usage:
                self._usage_forwarded = True
            elif not chunk.choices:
                return []
            else:
                chunk = chunk.model_copy(update={"usage": None})
        if not chunk.choices and chunk.usage is None:
            return []
        return [chunk]

    def _is_complete(self) -> bool:
        return self._done_seen

    def _eof_is_complete(self) -> bool:
        # Lenient: a stream that delivered a finish_reason but no [DONE] sentinel is complete.
        return self._finish is not None

    def _finish_reason(self) -> str | None:
        return self._finish

    def _observed_usage(self) -> UsageReport | None:
        if self._usage is None:
            return None
        return observed_usage(
            self._usage.prompt_tokens, self._usage.completion_tokens, self._usage.total_tokens
        )

    def _final_chunks(self, usage: UsageReport) -> list[ChatCompletionChunk]:
        if self._extra_adjustments:
            self.adjustments = (*self.adjustments, *dict.fromkeys(self._extra_adjustments))
        if self._wants_usage and not self._usage_forwarded:
            if usage.confidence is UsageConfidence.ESTIMATED and "usage_estimated" not in self.adjustments:
                self.adjustments = (*self.adjustments, "usage_estimated")
            return [
                ChatCompletionChunk(
                    id=self._last_id,
                    model=self._model,
                    choices=[],
                    usage=Usage(
                        prompt_tokens=usage.input_tokens,
                        completion_tokens=usage.output_tokens,
                        total_tokens=usage.total_tokens,
                    ),
                )
            ]
        return []


# --------------------------------------------------------------------------------------------------------
# Adapter
# --------------------------------------------------------------------------------------------------------


class OpenAICompatAdapter:
    """Adapter for OpenAI-compatible Chat Completions endpoints."""

    def __init__(
        self, profile: ProviderProfile, client: httpx.AsyncClient, *, egress: EgressGuard | None = None
    ) -> None:
        self.profile = profile
        self._client = client
        self._egress = egress

    async def _check_egress(self, base_url: str, allow_local: bool) -> None:
        guard = self._egress or default_egress_guard()
        await guard.check(base_url, allow_local=self.profile.is_local or allow_local)

    # -- helpers ---------------------------------------------------------------------------------------

    def _headers(
        self,
        secret: str | Secret | None,
        extra: Mapping[str, str] | None,
        *,
        optional: bool = False,
        stream: bool = False,
    ) -> httpx.Headers:
        q = self.profile.quirks
        return build_upstream_headers(
            base={
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if stream else "application/json",
            },
            profile_headers=[q.extra_headers, q.optional_headers] if optional else [q.extra_headers],
            caller_headers=extra,
            auth=self.profile.auth,
            secret=secret,
            allowed_caller=q.allowed_caller_headers,
        )

    def _get_headers(self, secret: Secret | None, extra: Mapping[str, str] | None) -> httpx.Headers:
        headers = self._headers(secret, extra)
        headers.pop("Content-Type", None)
        return headers

    def _secrets(self, secret: str | Secret | None) -> tuple[Secret, ...]:
        wrapped = Secret.wrap(secret)
        return (wrapped,) if wrapped else ()

    def _classify(
        self,
        status: int | None,
        body: bytes,
        headers: Mapping[str, str],
        secret: str | Secret | None,
        upstream_model: str | None = None,
    ) -> UpstreamError:
        q = self.profile.quirks
        return classify_openai_error(
            status,
            body,
            headers,
            secrets=self._secrets(secret),
            upstream_model=upstream_model,
            quota_reset_tz=q.quota_reset_tz,
            rules=q.error_rules,
        )

    def _build_request(self, req: AdapterRequest, *, stream: bool) -> tuple[httpx.Request, list[str]]:
        try:
            body, adjustments = build_chat_body(
                req.request,
                self.profile,
                req.upstream_model,
                stream=stream,
                max_output_tokens=req.max_output_tokens,
            )
        except ProtocolError as exc:
            raise UpstreamError(
                ErrorClass.INVALID_REQUEST,
                safe_message=exc.message,
                provider_code=exc.code,
                request_sent=False,
            ) from None
        timeout = compute_timeout(req.connect_timeout_s, req.read_timeout_s, req.remaining_s())
        http_req = self._client.build_request(
            "POST",
            _join_url(req.base_url, "/chat/completions"),
            content=json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
            headers=self._headers(
                req.secret, req.extra_headers, optional=req.send_optional_headers, stream=stream
            ),
            timeout=timeout,
        )
        return http_req, adjustments

    # -- chat ------------------------------------------------------------------------------------------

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
        http_req, adjustments = self._build_request(req, stream=False)
        await self._check_egress(req.base_url, req.allow_local)
        t0 = time.monotonic()
        try:
            resp = await self._client.send(http_req, stream=True, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise map_transport_error(exc) from None
        try:
            rate = parse_rate_limit_headers(resp.headers)
            if resp.status_code >= 300:
                body = await read_capped(resp)
                raise self._classify(resp.status_code, body, resp.headers, req.secret, req.upstream_model)
            try:
                body = await read_capped(resp, MAX_RESPONSE_BODY_BYTES, swallow=False)
            except httpx.HTTPError as exc:
                raise map_transport_error(exc) from None
        finally:
            await resp.aclose()
        latency_ms = (time.monotonic() - t0) * 1000
        data = parse_json_bytes(body)
        if not isinstance(data, dict):
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                http_status=resp.status_code,
                safe_message="response is not a JSON object",
                request_sent=True,
            )
        if data.get("error"):
            raise self._classify(None, body, resp.headers, req.secret, req.upstream_model)
        _normalize_raw_choices(data, adjustments, chunk=False)
        try:
            completion = ChatCompletion.model_validate(data)
        except ValidationError:
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                http_status=resp.status_code,
                safe_message="response does not match the chat completion schema",
                request_sent=True,
            ) from None
        if completion.usage is not None:
            u = completion.usage
            usage = observed_usage(u.prompt_tokens, u.completion_tokens, u.total_tokens)
        else:
            msg = completion.choices[0].message
            chars = len(msg.content or "") + sum(len(c.function.arguments) for c in msg.tool_calls or [])
            usage = estimate_usage(estimate_request_input_tokens(req.request), chars)
            adjustments.append("usage_estimated")
        return AdapterResult(
            response=completion,
            usage=usage,
            rate_limit=rate,
            latency_ms=latency_ms,
            http_status=resp.status_code,
            adjustments=tuple(dict.fromkeys(adjustments)),
        )

    def chat_stream(self, req: AdapterRequest) -> OpenAICompatStream:
        http_req, adjustments = self._build_request(req, stream=True)
        return OpenAICompatStream(
            self._client,
            http_req,
            req,
            tuple(adjustments),
            self._secrets(req.secret),
            classifier=lambda s, b, h: self._classify(s, b, h, req.secret, req.upstream_model),
            precheck=lambda: self._check_egress(req.base_url, req.allow_local),
        )

    # -- models / credentials --------------------------------------------------------------------------

    async def _get_json(
        self,
        path: str,
        *,
        secret: str | Secret | None,
        base_url: str,
        extra_headers: Mapping[str, str] | None,
        allow_local: bool = False,
    ) -> tuple[Any, httpx.Response]:
        secret = Secret.wrap(secret)  # never keep the raw value in this frame (N2)
        await self._check_egress(base_url, allow_local)
        request = self._client.build_request(
            "GET",
            join_profile_path(base_url, path),
            headers=self._get_headers(secret, extra_headers),
            timeout=httpx.Timeout(20.0, connect=10.0),
        )
        resp, body = await send_bounded(self._client, request)
        if resp.status_code >= 300:
            raise self._classify(resp.status_code, body[:65536], resp.headers, secret)
        data = parse_json_bytes(body)
        if data is None:
            raise UpstreamError(ErrorClass.MALFORMED_RESPONSE, safe_message="models response is not JSON")
        return data, resp

    async def list_models(
        self,
        *,
        secret: str | Secret | None,
        base_url: str,
        extra_headers: Mapping[str, str] | None = None,
        allow_local: bool = False,
    ) -> list[UpstreamModelInfo]:
        secret = Secret.wrap(secret)
        path = self.profile.quirks.models_path
        if path is None:
            return []
        data, _ = await self._get_json(
            path, secret=secret, base_url=base_url, extra_headers=extra_headers, allow_local=allow_local
        )
        quirks = self.profile.quirks
        items = data.get(quirks.models_list_field) if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE, safe_message="models response has no data list"
            )
        out: list[UpstreamModelInfo] = []
        id_field = quirks.models_id_field
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get(id_field), str):
                continue
            mid = quirks.listed_model_id(item[id_field])
            ctx = (
                item.get("context_length") or item.get("context_window") or _property(item, "context_window")
            )
            params = item.get("supported_parameters")
            pricing = item.get("pricing")
            name = item.get("name") if id_field != "name" else None
            out.append(
                UpstreamModelInfo(
                    id=mid,
                    owned_by=item.get("owned_by") if isinstance(item.get("owned_by"), str) else None,
                    display_name=name if isinstance(name, str) else None,
                    context_window=int(ctx) if isinstance(ctx, int | float) else None,
                    supported_parameters=tuple(str(p) for p in params) if isinstance(params, list) else None,
                    pricing_raw=pricing if isinstance(pricing, dict) else None,
                )
            )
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
        path = self.profile.quirks.credential_check_path
        try:
            if path == self.profile.quirks.models_path:
                models = await self.list_models(
                    secret=secret, base_url=base_url, extra_headers=extra_headers, allow_local=allow_local
                )
                return CredentialCheck(ok=True, model_count=len(models), http_status=200)
            _, resp = await self._get_json(
                path, secret=secret, base_url=base_url, extra_headers=extra_headers, allow_local=allow_local
            )
            return CredentialCheck(ok=True, http_status=resp.status_code)
        except UpstreamError as err:
            return CredentialCheck(
                ok=False,
                error_class=err.error_class,
                safe_message=err.safe_message,
                http_status=err.http_status,
            )

    # -- embeddings ------------------------------------------------------------------------------------

    async def embeddings(self, req: EmbeddingsAdapterRequest) -> EmbeddingsResult:
        if not self.profile.quirks.supports_embeddings:
            raise UnsupportedByProfile("embeddings", self.profile.slug)
        body = req.request.model_dump(mode="json", exclude_none=True)
        body["model"] = f"{self.profile.quirks.model_prefix}{req.upstream_model}"
        timeout = compute_timeout(
            req.connect_timeout_s,
            req.read_timeout_s,
            None if req.deadline is None else req.deadline - time.monotonic(),
        )
        await self._check_egress(req.base_url, req.allow_local)
        t0 = time.monotonic()
        request = self._client.build_request(
            "POST",
            _join_url(req.base_url, "/embeddings"),
            content=json.dumps(body).encode(),
            headers=self._headers(req.secret, req.extra_headers),
            timeout=timeout,
        )
        resp, raw = await send_bounded(self._client, request, wall_s=max(req.read_timeout_s, 1.0))
        rate = parse_rate_limit_headers(resp.headers)
        if resp.status_code >= 300:
            raise self._classify(resp.status_code, raw[:65536], resp.headers, req.secret, req.upstream_model)
        try:
            parsed = EmbeddingsResponse.model_validate_json(raw)
        except (ValidationError, RecursionError):
            raise UpstreamError(
                ErrorClass.MALFORMED_RESPONSE,
                safe_message="embeddings response has an unexpected shape",
                request_sent=True,
            ) from None
        if parsed.usage is not None:
            usage = observed_usage(parsed.usage.prompt_tokens, 0, parsed.usage.total_tokens)
        else:
            inp = req.request.input
            text = inp if isinstance(inp, str) else json.dumps(inp)
            usage = estimate_usage(max(1, len(text) // 3), 0)
        return EmbeddingsResult(
            response=parsed, usage=usage, rate_limit=rate, latency_ms=(time.monotonic() - t0) * 1000
        )
