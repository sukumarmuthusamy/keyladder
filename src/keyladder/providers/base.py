"""Provider adapter contract: error taxonomy, fallback policy, profiles, request/result types.

Adapters are pure HTTP translators. They receive a decrypted secret and a normalized request, and they
cannot choose another provider, touch budgets or read the database (see docs/architecture.md section 2).
"""

from __future__ import annotations

import contextlib
import email.utils
import math
import re
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol, Self, runtime_checkable
from urllib.parse import urlsplit, urlunsplit

import httpx

from keyladder.protocol.openai_chat import (
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionRequest,
    EmbeddingsRequest,
    EmbeddingsResponse,
)

# --------------------------------------------------------------------------------------------------------
# Error taxonomy (architecture section 6) and policy table
# --------------------------------------------------------------------------------------------------------


class ErrorClass(StrEnum):
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    AUTH_FAILED = "auth_failed"
    PERMISSION_DENIED = "permission_denied"
    MODEL_NOT_FOUND = "model_not_found"
    INVALID_REQUEST = "invalid_request"
    CONTEXT_TOO_LONG = "context_too_long"
    CONTENT_FILTERED = "content_filtered"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"
    CONNECT_ERROR = "connect_error"
    CONNECT_TIMEOUT = "connect_timeout"
    READ_TIMEOUT = "read_timeout"
    MALFORMED_RESPONSE = "malformed_response"
    STREAM_INTERRUPTED = "stream_interrupted"
    CANCELLED = "cancelled"


class CooldownScope(StrEnum):
    DEPLOYMENT = "deployment"
    CREDENTIAL = "credential"
    POOL = "pool"
    NONE = "none"


class LedgerOutcome(StrEnum):
    SETTLED = "settled"
    RELEASED = "released"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class FallbackDecision:
    """What the executor does after a failed attempt.

    ``fallback``: try the next candidate. ``cooldown_scope``: what to cool down / quarantine.
    ``ledger_outcome``: how to finish the attempt's reservation. ``trips_circuit``: count the failure
    against the deployment's circuit breaker. ``quarantine``: credential must be re-validated before use.
    ``disable_deployment``: deployment disabled until re-validated (model_not_found).
    """

    fallback: bool
    cooldown_scope: CooldownScope
    ledger_outcome: LedgerOutcome
    trips_circuit: bool = False
    quarantine: bool = False
    disable_deployment: bool = False


_CIRCUIT_CLASSES = frozenset(
    {
        ErrorClass.UPSTREAM_UNAVAILABLE,
        ErrorClass.CONNECT_ERROR,
        ErrorClass.CONNECT_TIMEOUT,
        ErrorClass.READ_TIMEOUT,
        ErrorClass.MALFORMED_RESPONSE,
        ErrorClass.STREAM_INTERRUPTED,
    }
)
_NOT_SENT_BY_DEFAULT = frozenset({ErrorClass.CONNECT_ERROR, ErrorClass.CONNECT_TIMEOUT})


def fallback_action(
    error_class: ErrorClass,
    *,
    committed_stream: bool,
    retry_uncertain: bool,
    request_sent: bool | None = None,
    in_pool: bool = False,
) -> FallbackDecision:
    """Policy table from docs/architecture.md section 6.

    ``committed_stream``: at least one byte was already forwarded to the client; fallback is then never
    allowed. ``request_sent``: whether the request body reached the upstream (``None`` = class default:
    false for connect_error/connect_timeout, true otherwise). ``in_pool``: credential belongs to a quota
    pool, so quota exhaustion cools down the pool instead of the single credential.
    """
    sent = (error_class not in _NOT_SENT_BY_DEFAULT) if request_sent is None else request_sent
    ec = error_class
    if ec is ErrorClass.RATE_LIMITED:
        d = FallbackDecision(True, CooldownScope.DEPLOYMENT, LedgerOutcome.SETTLED)
    elif ec is ErrorClass.QUOTA_EXHAUSTED:
        d = FallbackDecision(
            True, CooldownScope.POOL if in_pool else CooldownScope.CREDENTIAL, LedgerOutcome.SETTLED
        )
    elif ec in (ErrorClass.AUTH_FAILED, ErrorClass.PERMISSION_DENIED):
        d = FallbackDecision(True, CooldownScope.CREDENTIAL, LedgerOutcome.SETTLED, quarantine=True)
    elif ec is ErrorClass.MODEL_NOT_FOUND:
        d = FallbackDecision(True, CooldownScope.DEPLOYMENT, LedgerOutcome.SETTLED, disable_deployment=True)
    elif ec in (ErrorClass.UPSTREAM_UNAVAILABLE, ErrorClass.CONNECT_ERROR):
        d = FallbackDecision(
            True,
            CooldownScope.DEPLOYMENT,
            LedgerOutcome.SETTLED if sent else LedgerOutcome.RELEASED,
            trips_circuit=True,
        )
    elif ec is ErrorClass.CONNECT_TIMEOUT:
        d = FallbackDecision(
            True,
            CooldownScope.DEPLOYMENT,
            LedgerOutcome.SETTLED if (request_sent is True) else LedgerOutcome.RELEASED,
            trips_circuit=True,
        )
    elif ec is ErrorClass.READ_TIMEOUT:
        d = FallbackDecision(
            retry_uncertain, CooldownScope.DEPLOYMENT, LedgerOutcome.UNCERTAIN, trips_circuit=True
        )
    elif ec in (ErrorClass.INVALID_REQUEST, ErrorClass.CONTEXT_TOO_LONG, ErrorClass.CONTENT_FILTERED):
        d = FallbackDecision(False, CooldownScope.NONE, LedgerOutcome.SETTLED)
    elif ec is ErrorClass.MALFORMED_RESPONSE:
        d = FallbackDecision(True, CooldownScope.DEPLOYMENT, LedgerOutcome.SETTLED, trips_circuit=True)
    elif ec is ErrorClass.STREAM_INTERRUPTED:
        d = FallbackDecision(False, CooldownScope.DEPLOYMENT, LedgerOutcome.SETTLED, trips_circuit=True)
    else:  # CANCELLED: the client went away; the upstream may still bill a dispatched request.
        d = FallbackDecision(
            False, CooldownScope.NONE, LedgerOutcome.UNCERTAIN if sent else LedgerOutcome.RELEASED
        )
    if committed_stream and d.fallback:
        d = replace(d, fallback=False)
    return d


# --------------------------------------------------------------------------------------------------------
# Secrets and scrubbing
# --------------------------------------------------------------------------------------------------------


class Secret:
    """Opaque holder for a decrypted provider secret.

    ``repr()``/``str()``/f-strings show ``[REDACTED]``, so the value never appears in logs, exception
    messages or frame locals captured by error reporters (review H2/N2). Call ``reveal()`` only at the
    point of use (header building, exact-match scrubbing) and never bind the result to a long-lived local.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret([REDACTED])"

    def __str__(self) -> str:
        return "[REDACTED]"

    def __format__(self, spec: str) -> str:
        return "[REDACTED]"

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Secret):
            return self._value == other._value
        return NotImplemented

    def __hash__(self) -> int:
        return hash(("Secret", self._value))

    def __reduce__(self) -> Any:
        raise TypeError("Secret objects cannot be pickled")

    @classmethod
    def wrap(cls, value: str | Secret | None) -> Secret | None:
        if value is None or isinstance(value, Secret):
            return value
        return cls(value)


SecretLike = str | Secret


def reveal(value: str | Secret | None) -> str | None:
    return value.reveal() if isinstance(value, Secret) else value


SAFE_MESSAGE_MAX_LEN = 300
_REDACTED = "[REDACTED]"
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=\-]{6,}"),
    re.compile(r"(?i)(x-api-key|api[_-]?key|authorization|access[_-]?token|secret|password)\s*[:=]\s*\S+"),
    re.compile(r"\bsk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bkl-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bnvapi-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bgsk_[A-Za-z0-9]{8,}"),
    re.compile(r"\bcsk-[A-Za-z0-9]{8,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\bey[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"),  # JWT
    re.compile(r"[A-Za-z0-9_\-+/]{40,}={0,2}"),  # long opaque blobs (keys, tokens)
)
#: C0/C1 controls (including newlines) and Unicode bidi/format overrides (log and dashboard spoofing)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]")


def scrub(
    text: str | None, *, secrets: Sequence[str | Secret] = (), max_len: int = SAFE_MESSAGE_MAX_LEN
) -> str:
    """Remove anything resembling credentials from upstream text and cap its length.

    Exact ``secrets`` (e.g. the credential used for the call) are removed first, then generic patterns.
    """
    if not text:
        return ""
    out = text
    for item in secrets:
        if item and len(raw := (item.reveal() if isinstance(item, Secret) else item)) >= 4:
            out = out.replace(raw, _REDACTED)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(_REDACTED, out)
    out = _CONTROL.sub(" ", out).strip()
    if len(out) > max_len:
        out = out[: max_len - 1].rstrip() + "…"
    return out


class UpstreamError(Exception):
    """A classified upstream failure. ``safe_message`` is always scrubbed and length-capped."""

    def __init__(
        self,
        error_class: ErrorClass,
        *,
        http_status: int | None = None,
        retry_after_s: float | None = None,
        safe_message: str = "",
        provider_code: str | None = None,
        request_sent: bool | None = None,
        rate_limit: RateLimitInfo | None = None,
        secrets: Sequence[str | Secret] = (),
    ) -> None:
        self.error_class = error_class
        self.http_status = http_status
        self.retry_after_s = retry_after_s
        self.safe_message = scrub(safe_message, secrets=secrets) or error_class.value
        self.provider_code = scrub(provider_code, secrets=secrets, max_len=64) if provider_code else None
        self.request_sent = request_sent
        self.rate_limit = rate_limit
        super().__init__(f"{error_class.value}: {self.safe_message}")

    def decision(
        self, *, committed_stream: bool, retry_uncertain: bool, in_pool: bool = False
    ) -> FallbackDecision:
        return fallback_action(
            self.error_class,
            committed_stream=committed_stream,
            retry_uncertain=retry_uncertain,
            request_sent=self.request_sent,
            in_pool=in_pool,
        )


# --------------------------------------------------------------------------------------------------------
# Retry-After and rate-limit headers
# --------------------------------------------------------------------------------------------------------

RETRY_AFTER_CAP_S = 3600.0


def parse_retry_after(
    value: str | None, *, now: datetime | None = None, cap_s: float = RETRY_AFTER_CAP_S
) -> float | None:
    """Parse ``Retry-After`` (delta-seconds or HTTP-date). Never negative, capped at ``cap_s``."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    seconds: float | None
    try:
        seconds = float(v)
        if math.isnan(seconds) or math.isinf(seconds):
            return None
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(v)
        except (TypeError, ValueError, IndexError):
            return None
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        ref = now or datetime.now(UTC)
        seconds = (dt - ref).total_seconds()
    return min(max(seconds, 0.0), cap_s)


_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration(
    value: str | None, *, now: datetime | None = None, cap_s: float = 86400.0 * 31
) -> float | None:
    """Parse rate-limit reset values: ``"1m30.5s"``, ``"250ms"``, ``"12"`` (seconds), or an RFC 3339 /
    HTTP date (returned as seconds from ``now``). Never negative; ``None`` if unparseable."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    try:
        num = float(v)
    except (ValueError, OverflowError):
        num = None
    if num is not None:
        if not math.isfinite(num):
            return None
        if num > 1e9:
            # An absolute epoch, not a duration (OpenRouter X-RateLimit-Reset is epoch milliseconds).
            ref_ts = (now or datetime.now(UTC)).timestamp()
            epoch_s = num / 1000.0 if num > 1e12 else num
            return min(max(epoch_s - ref_ts, 0.0), cap_s)
        return min(max(num, 0.0), cap_s)
    parts = _DURATION_PART.findall(v)
    if parts and "".join(n + u for n, u in parts) == v:
        total = 0.0
        for num, unit in parts:
            n = float(num)
            total += {"ms": n / 1000, "s": n, "m": n * 60, "h": n * 3600}[unit]
        return min(total, cap_s)
    ref = now or datetime.now(UTC)
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(v)
        except (TypeError, ValueError, IndexError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return min(max((dt - ref).total_seconds(), 0.0), cap_s)


def _int_header(headers: Mapping[str, str], name: str) -> int | None:
    v = headers.get(name)
    if v is None:
        return None
    try:
        f = float(v.strip())
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(f) or abs(f) > 1e15:
        return None
    return int(f)


@dataclass(frozen=True, slots=True)
class RateLimitInfo:
    """Provider-reported rate-limit snapshot (``source`` is always ``provider_reported``)."""

    limit_requests: int | None = None
    remaining_requests: int | None = None
    reset_requests_s: float | None = None
    limit_tokens: int | None = None
    remaining_tokens: int | None = None
    reset_tokens_s: float | None = None
    retry_after_s: float | None = None
    source: Literal["provider_reported"] = "provider_reported"

    @property
    def is_empty(self) -> bool:
        return all(
            getattr(self, f) is None
            for f in (
                "limit_requests",
                "remaining_requests",
                "reset_requests_s",
                "limit_tokens",
                "remaining_tokens",
                "reset_tokens_s",
                "retry_after_s",
            )
        )


def parse_rate_limit_headers(
    headers: Mapping[str, str], *, now: datetime | None = None, cap_s: float = RETRY_AFTER_CAP_S
) -> RateLimitInfo | None:
    """Parse OpenAI-style (``x-ratelimit-*``) and Anthropic-style (``anthropic-ratelimit-*``) headers plus
    ``retry-after`` / ``retry-after-ms``. ``headers`` lookups must be case-insensitive (httpx.Headers)."""
    retry_after = parse_retry_after(headers.get("retry-after"), now=now, cap_s=cap_s)
    ms = headers.get("retry-after-ms")
    if ms is not None:
        with contextlib.suppress(ValueError, OverflowError):
            ms_f = float(ms)
            if math.isfinite(ms_f):
                retry_after = min(max(ms_f / 1000.0, 0.0), cap_s)
    if headers.get("x-ratelimit-limit-requests") is not None or headers.get("x-ratelimit-remaining-requests"):
        info = RateLimitInfo(
            limit_requests=_int_header(headers, "x-ratelimit-limit-requests"),
            remaining_requests=_int_header(headers, "x-ratelimit-remaining-requests"),
            reset_requests_s=parse_duration(headers.get("x-ratelimit-reset-requests"), now=now),
            limit_tokens=_int_header(headers, "x-ratelimit-limit-tokens"),
            remaining_tokens=_int_header(headers, "x-ratelimit-remaining-tokens"),
            reset_tokens_s=parse_duration(headers.get("x-ratelimit-reset-tokens"), now=now),
            retry_after_s=retry_after,
        )
    elif headers.get("anthropic-ratelimit-requests-limit") is not None:
        info = RateLimitInfo(
            limit_requests=_int_header(headers, "anthropic-ratelimit-requests-limit"),
            remaining_requests=_int_header(headers, "anthropic-ratelimit-requests-remaining"),
            reset_requests_s=parse_duration(headers.get("anthropic-ratelimit-requests-reset"), now=now),
            limit_tokens=_int_header(headers, "anthropic-ratelimit-tokens-limit"),
            remaining_tokens=_int_header(headers, "anthropic-ratelimit-tokens-remaining"),
            reset_tokens_s=parse_duration(headers.get("anthropic-ratelimit-tokens-reset"), now=now),
            retry_after_s=retry_after,
        )
    else:
        info = RateLimitInfo(
            limit_requests=_int_header(headers, "x-ratelimit-limit"),
            remaining_requests=_int_header(headers, "x-ratelimit-remaining"),
            reset_requests_s=parse_duration(headers.get("x-ratelimit-reset"), now=now),
            retry_after_s=retry_after,
        )
    return None if info.is_empty else info


# --------------------------------------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------------------------------------

AdapterType = str  # "openai_compat" | "anthropic" | "mock" | plugin-provided


@dataclass(frozen=True, slots=True)
class AuthScheme:
    """How the secret is sent: ``bearer`` (Authorization: Bearer), ``header`` (custom header name with
    optional prefix) or ``none`` (local servers)."""

    kind: Literal["bearer", "header", "none"] = "bearer"
    header_name: str = "Authorization"
    prefix: str = "Bearer "


@dataclass(frozen=True, slots=True)
class ErrorRule:
    """Per-profile classification override, checked before the generic rules.

    Matches when ``status`` is ``None`` or equals the HTTP status (``0`` = in-stream error object) and
    ``contains`` (lower-case) occurs in the provider's error message or code.
    """

    contains: str
    error_class: ErrorClass
    status: int | None = None

    def __post_init__(self) -> None:
        if len(self.contains.strip()) < 3:
            raise ValueError(
                "ErrorRule.contains must be at least 3 non-blank characters (it would match everything)"
            )


@dataclass(frozen=True, slots=True)
class ProfileQuirks:
    """Data-driven provider differences. Everything here can be corrected in YAML without code changes."""

    #: ``{"max_tokens": "max_completion_tokens"}`` renames a request field before sending.
    rename_params: Mapping[str, str] = field(default_factory=dict)
    #: request fields the upstream does not accept and that are safe to omit (dropped, recorded as an
    #: adjustment). Top-level field names, or ``messages[].name``.
    drop_params: frozenset[str] = frozenset()
    #: request fields the upstream does not accept and whose omission would change semantics: a request
    #: that sets one is refused before dispatch (``UnsupportedByProfile``).
    reject_params: frozenset[str] = frozenset()
    #: passthrough fields (see protocol) this upstream accepts; others are dropped with an adjustment.
    passthrough_params: frozenset[str] = frozenset({"logit_bias", "top_k"})
    supports_stream_usage: bool = True
    supports_embeddings: bool = False
    #: prefix prepended to the upstream model id when sending (and stripped from listed ids).
    model_prefix: str = ""
    #: prefix the provider's model listing puts in front of ids that requests use without it (Gemini's
    #: OpenAI-compatible ``GET /models`` returns ``models/gemini-2.5-flash``). Only stripped when reading
    #: upstream model lists (see ``ProfileQuirks.listed_model_id``); never sent.
    model_id_prefix: str = ""
    #: headers always sent (non-secret).
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    #: headers only sent when the owner opts in (e.g. OpenRouter attribution headers).
    optional_headers: Mapping[str, str] = field(default_factory=dict)
    #: how to verify a credential: ``models`` (GET /models) or a path relative to base_url (see
    #: ``join_profile_path``: a leading ``../`` climbs one base_url path segment, staying on the same host).
    credential_check_path: str = "/models"
    #: models endpoint path relative to base_url (``None`` = provider has no listing); same rules.
    models_path: str | None = "/models"
    #: key of the model list in the listing's JSON object (OpenAI: ``data``; Cloudflare: ``result``).
    models_list_field: str = "data"
    #: key of the model id in each listed entry (OpenAI: ``id``; Cloudflare's model search: ``name``).
    models_id_field: str = "id"
    #: default max_tokens when the upstream requires one (Anthropic) and the client sent none.
    default_max_tokens: int = 4096
    #: timezone in which provider-side daily quotas reset; daily-quota cooldowns last until local midnight.
    quota_reset_tz: str | None = None
    #: classification overrides (see ``ErrorRule``), applied before the generic rules.
    error_rules: tuple[ErrorRule, ...] = ()
    #: extra request headers a caller (``AdapterRequest.extra_headers``) may set for this provider,
    #: lower-case. Everything else from callers is dropped (see ``CALLER_HEADER_ALLOWLIST``).
    allowed_caller_headers: frozenset[str] = frozenset()

    def listed_model_id(self, model_id: str) -> str:
        """Normalise an id from the provider's model listing to the id Keyladder stores and routes on.

        Strips ``model_id_prefix`` and ``model_prefix`` (each once, when present). Idempotent for real ids, so
        callers comparing upstream lists with the registry may apply it to already-normalised ids.
        """
        for prefix in (self.model_id_prefix, self.model_prefix):
            if prefix and model_id.startswith(prefix) and len(model_id) > len(prefix):
                model_id = model_id[len(prefix) :]
        return model_id


#: endpoint paths a profile may declare: optional ``../`` prefixes, a plain path, an optional plain query.
PROFILE_PATH_RE = re.compile(r"^(?:\.\./)*/?[A-Za-z0-9._~%/-]*(?:\?[A-Za-z0-9._~%=&+-]*)?$")


def join_profile_path(base_url: str, path: str) -> str:
    """The URL of a profile endpoint (``credential_check_path`` / ``models_path``) for ``base_url``.

    ``/models`` or ``models`` is appended to ``base_url``. Each leading ``../`` first removes one trailing
    path segment of ``base_url`` (RFC 3986 dot-segment semantics), so Cloudflare's
    ``.../accounts/{id}/ai/v1`` with ``../models/search`` gives ``.../accounts/{id}/ai/models/search``.
    Scheme and host never change. Raises ``ValueError`` for a malformed path or one that climbs above the
    root (the catalog loader checks bundled paths with this).
    """
    if not PROFILE_PATH_RE.fullmatch(path):
        raise ValueError(f"invalid profile path {path!r}")
    ups = 0
    rest = path
    while rest.startswith("../"):
        ups += 1
        rest = rest[3:]
    rest_path, _, query = rest.partition("?")
    parts = [p for p in rest_path.split("/") if p]
    if "//" in rest_path or any(p in {".", ".."} for p in parts):
        raise ValueError(f"profile path {path!r} has empty or dot segments after the leading ../")
    if not ups:
        return base_url.rstrip("/") + "/" + path.lstrip("/")
    split = urlsplit(base_url)
    segments = [s for s in split.path.split("/") if s]
    if ups > len(segments):
        raise ValueError(f"profile path {path!r} climbs above the base URL root")
    segments = segments[: len(segments) - ups]
    return urlunsplit((split.scheme, split.netloc, "/" + "/".join([*segments, *parts]), query, ""))


@dataclass(frozen=True, slots=True)
class Verification:
    status: Literal["documented_unverified", "verified"] = "documented_unverified"
    checked: str = ""
    notes: str = ""


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    slug: str
    display_name: str
    adapter_type: AdapterType
    base_url: str
    auth: AuthScheme = field(default_factory=AuthScheme)
    quirks: ProfileQuirks = field(default_factory=ProfileQuirks)
    is_local: bool = False
    #: variables that must be substituted into ``base_url`` (e.g. ``account_id``); values come from the
    #: credential/provider config and are validated by ``catalog.egress.render_base_url``.
    base_url_variables: tuple[str, ...] = ()
    #: owner may replace the base URL (custom endpoints, local servers, mock).
    base_url_overridable: bool = False
    free_tier_notes: str = ""
    docs_url: str = ""
    verification: Verification = field(default_factory=Verification)


# --------------------------------------------------------------------------------------------------------
# Adapter request / result types
# --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AdapterRequest:
    """Everything an adapter needs for one attempt."""

    request: ChatCompletionRequest
    upstream_model: str
    #: decrypted provider secret. A plain ``str`` is wrapped into ``Secret`` on construction, so the
    #: value is never visible in ``repr()``, logs or captured frame locals (review H2/N2).
    secret: Secret | str | None = field(repr=False)
    base_url: str
    #: absolute deadline on the ``time.monotonic()`` clock; ``None`` = adapter defaults only.
    deadline: float | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    connect_timeout_s: float = 10.0
    read_timeout_s: float = 120.0
    #: streaming only: max wait for the first upstream event (``None`` = read_timeout_s).
    first_byte_timeout_s: float | None = None
    #: model's documented max output, used as an upper bound for defaulted max_tokens.
    model_max_output_tokens: int | None = None
    request_id: str | None = None
    #: opt-in for ``ProfileQuirks.optional_headers``.
    send_optional_headers: bool = False
    #: the owner marked this endpoint local (custom endpoint on a private address). Bundled local
    #: profiles (``is_local``) do not need it. Gates the connect-time egress check.
    allow_local: bool = False
    #: paid candidates: ``PlannedCandidate.enforce_max_output_tokens``. Sent upstream as the max output
    #: when the client set none, so the cost reservation stays an upper bound (review M10).
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "secret", Secret.wrap(self.secret))

    def remaining_s(self) -> float | None:
        if self.deadline is None:
            return None
        return self.deadline - time.monotonic()


class UsageConfidence(StrEnum):
    OBSERVED = "observed"
    ESTIMATED = "estimated"


@dataclass(frozen=True, slots=True)
class UsageReport:
    input_tokens: int
    output_tokens: int
    total_tokens: int
    confidence: UsageConfidence


@dataclass(frozen=True, slots=True)
class AdapterResult:
    response: ChatCompletion
    usage: UsageReport
    rate_limit: RateLimitInfo | None
    latency_ms: float
    http_status: int
    adjustments: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StreamSummary:
    usage: UsageReport
    finish_reason: str | None
    rate_limit: RateLimitInfo | None
    first_byte_ms: float | None
    latency_ms: float
    chunks: int
    adjustments: tuple[str, ...] = ()


class AdapterStream(Protocol):
    """A single upstream streaming attempt.

    Usage::

        async with adapter.chat_stream(req) as stream:   # connects; raises UpstreamError pre-commit
            async for chunk in stream:                    # raises UpstreamError mid-stream
                ...
        summary = stream.summary                          # set once the stream finished cleanly

    Leaving the ``async with`` block early (or calling ``aclose()``) closes the upstream response.
    """

    summary: StreamSummary | None
    rate_limit: RateLimitInfo | None
    adjustments: tuple[str, ...]

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, *exc: object) -> None: ...

    def __aiter__(self) -> AsyncIterator[ChatCompletionChunk]: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class UpstreamModelInfo:
    """One entry from a provider's model listing (provider-reported, unverified)."""

    id: str
    owned_by: str | None = None
    display_name: str | None = None
    context_window: int | None = None
    supported_parameters: tuple[str, ...] | None = None
    pricing_raw: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CredentialCheck:
    ok: bool
    error_class: ErrorClass | None = None
    safe_message: str = ""
    model_count: int | None = None
    http_status: int | None = None


@dataclass(frozen=True, slots=True)
class EmbeddingsAdapterRequest:
    request: EmbeddingsRequest
    upstream_model: str
    secret: Secret | str | None = field(repr=False)
    base_url: str
    deadline: float | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    connect_timeout_s: float = 10.0
    read_timeout_s: float = 60.0
    allow_local: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "secret", Secret.wrap(self.secret))


@dataclass(frozen=True, slots=True)
class EmbeddingsResult:
    response: EmbeddingsResponse
    usage: UsageReport
    rate_limit: RateLimitInfo | None
    latency_ms: float


@runtime_checkable
class ProviderAdapter(Protocol):
    profile: ProviderProfile

    async def chat(self, req: AdapterRequest) -> AdapterResult: ...

    def chat_stream(self, req: AdapterRequest) -> AdapterStream: ...

    async def list_models(
        self,
        *,
        secret: str | Secret | None,
        base_url: str,
        extra_headers: Mapping[str, str] | None = None,
    ) -> list[UpstreamModelInfo]: ...

    async def check_credential(
        self,
        *,
        secret: str | Secret | None,
        base_url: str,
        extra_headers: Mapping[str, str] | None = None,
    ) -> CredentialCheck: ...


@runtime_checkable
class EmbeddingsCapable(Protocol):
    async def embeddings(self, req: EmbeddingsAdapterRequest) -> EmbeddingsResult: ...


#: Header names an AdapterRequest may never set (they carry secrets or framing).
FORBIDDEN_EXTRA_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-goog-api-key",
        "cookie",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "anthropic-version",
    }
)


def safe_extra_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Drop forbidden or malformed caller-supplied headers."""
    out: dict[str, str] = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk in FORBIDDEN_EXTRA_HEADERS or not re.fullmatch(r"[A-Za-z0-9\-]{1,64}", k):
            continue
        if "\r" in v or "\n" in v or len(v) > 1024:
            continue
        out[k] = v
    return out


#: request headers a caller may set through ``AdapterRequest.extra_headers`` on every provider
#: (tracing only). Anything else must be allowlisted per profile (``allowed_caller_headers``).
CALLER_HEADER_ALLOWLIST = frozenset({"x-request-id", "x-keyladder-request-id", "traceparent", "tracestate"})


def build_upstream_headers(
    *,
    base: Mapping[str, str],
    profile_headers: Sequence[Mapping[str, str]],
    caller_headers: Mapping[str, str] | None,
    auth: AuthScheme,
    secret: str | Secret | None,
    allowed_caller: frozenset[str] = frozenset(),
) -> httpx.Headers:
    """Merge headers case-insensitively, auth last and authoritative (review M12).

    * profile headers (owner/catalog data) may not set framing headers or the profile's auth header;
    * caller headers must be in ``CALLER_HEADER_ALLOWLIST`` or ``allowed_caller`` (lower-case);
    * the auth header is *set* (replacing any same-name header in any letter case), so exactly one
      value — the real secret — is ever sent.
    """
    h = httpx.Headers(base)
    auth_name = auth.header_name.lower() if auth.kind == "header" else "authorization"
    blocked = FORBIDDEN_EXTRA_HEADERS | {auth_name}
    for src in profile_headers:
        for k, v in safe_extra_headers(src).items():
            if k.lower() not in blocked:
                h[k] = v
    if caller_headers:
        allowed = CALLER_HEADER_ALLOWLIST | allowed_caller
        for k, v in safe_extra_headers(caller_headers).items():
            lk = k.lower()
            if lk in allowed and lk not in blocked:
                h[k] = v
    for k, v in auth_headers(auth, secret).items():
        h[k] = v
    return h


def auth_headers(auth: AuthScheme, secret: str | Secret | None) -> dict[str, str]:
    """The auth header for ``secret``; the only place a ``Secret`` is unwrapped for sending."""
    if auth.kind == "none" or not secret:
        return {}
    if auth.kind == "bearer":
        return {"Authorization": f"Bearer {reveal(secret)}"}
    return {auth.header_name: f"{auth.prefix}{reveal(secret)}"}


def estimate_usage(input_tokens: int, output_text_chars: int) -> UsageReport:
    """Estimated usage when the upstream reports none (output: ceil(chars/3), see protocol.tokens)."""
    out = math.ceil(output_text_chars / 3) if output_text_chars else 0
    return UsageReport(input_tokens, out, input_tokens + out, UsageConfidence.ESTIMATED)
