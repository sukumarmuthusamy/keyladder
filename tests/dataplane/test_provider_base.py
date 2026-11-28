from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from keyladder.providers.base import (
    CooldownScope as S,
)
from keyladder.providers.base import (
    ErrorClass as E,
)
from keyladder.providers.base import (
    LedgerOutcome as L,
)
from keyladder.providers.base import (
    UpstreamError,
    fallback_action,
    parse_duration,
    parse_rate_limit_headers,
    parse_retry_after,
    safe_extra_headers,
    scrub,
)

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)

# (class, fallback, scope, ledger) for a non-committed request with retry_uncertain=False
TABLE = [
    (E.RATE_LIMITED, True, S.DEPLOYMENT, L.SETTLED),
    (E.QUOTA_EXHAUSTED, True, S.CREDENTIAL, L.SETTLED),
    (E.AUTH_FAILED, True, S.CREDENTIAL, L.SETTLED),
    (E.PERMISSION_DENIED, True, S.CREDENTIAL, L.SETTLED),
    (E.MODEL_NOT_FOUND, True, S.DEPLOYMENT, L.SETTLED),
    (E.UPSTREAM_UNAVAILABLE, True, S.DEPLOYMENT, L.SETTLED),
    (E.CONNECT_ERROR, True, S.DEPLOYMENT, L.RELEASED),
    (E.CONNECT_TIMEOUT, True, S.DEPLOYMENT, L.RELEASED),
    (E.READ_TIMEOUT, False, S.DEPLOYMENT, L.UNCERTAIN),
    (E.INVALID_REQUEST, False, S.NONE, L.SETTLED),
    (E.CONTEXT_TOO_LONG, False, S.NONE, L.SETTLED),
    (E.CONTENT_FILTERED, False, S.NONE, L.SETTLED),
    (E.MALFORMED_RESPONSE, True, S.DEPLOYMENT, L.SETTLED),
    (E.STREAM_INTERRUPTED, False, S.DEPLOYMENT, L.SETTLED),
    (E.CANCELLED, False, S.NONE, L.UNCERTAIN),
]


def test_error_class_enum_is_exactly_architecture_section_6() -> None:
    assert {e.value for e in E} == {
        "rate_limited",
        "quota_exhausted",
        "auth_failed",
        "permission_denied",
        "model_not_found",
        "invalid_request",
        "context_too_long",
        "content_filtered",
        "upstream_unavailable",
        "connect_error",
        "connect_timeout",
        "read_timeout",
        "malformed_response",
        "stream_interrupted",
        "cancelled",
    }
    assert {row[0] for row in TABLE} == set(E)


@pytest.mark.parametrize(("ec", "fb", "scope", "ledger"), TABLE)
def test_policy_table(ec: E, fb: bool, scope: S, ledger: L) -> None:
    d = fallback_action(ec, committed_stream=False, retry_uncertain=False)
    assert (d.fallback, d.cooldown_scope, d.ledger_outcome) == (fb, scope, ledger)


@pytest.mark.parametrize("ec", list(E))
def test_committed_stream_never_falls_back(ec: E) -> None:
    assert fallback_action(ec, committed_stream=True, retry_uncertain=True).fallback is False


def test_policy_modifiers() -> None:
    assert fallback_action(E.READ_TIMEOUT, committed_stream=False, retry_uncertain=True).fallback is True
    assert (
        fallback_action(
            E.QUOTA_EXHAUSTED, committed_stream=False, retry_uncertain=False, in_pool=True
        ).cooldown_scope
        is S.POOL
    )
    assert (
        fallback_action(
            E.UPSTREAM_UNAVAILABLE, committed_stream=False, retry_uncertain=False, request_sent=False
        ).ledger_outcome
        is L.RELEASED
    )
    assert (
        fallback_action(
            E.CANCELLED, committed_stream=False, retry_uncertain=False, request_sent=False
        ).ledger_outcome
        is L.RELEASED
    )
    d = fallback_action(E.AUTH_FAILED, committed_stream=False, retry_uncertain=False)
    assert d.quarantine and not d.trips_circuit
    assert fallback_action(
        E.MODEL_NOT_FOUND, committed_stream=False, retry_uncertain=False
    ).disable_deployment
    for ec in (
        E.UPSTREAM_UNAVAILABLE,
        E.CONNECT_ERROR,
        E.CONNECT_TIMEOUT,
        E.READ_TIMEOUT,
        E.MALFORMED_RESPONSE,
        E.STREAM_INTERRUPTED,
    ):
        assert fallback_action(ec, committed_stream=False, retry_uncertain=False).trips_circuit


@pytest.mark.parametrize(
    "secret_text",
    [
        "Bearer sk-abcdefghijklmnop1234",
        "Incorrect API key provided: sk-proj-AbCdEf1234567890xyz",
        "key=AIzaSyA1234567890abcdefghijklmnopqrstuv",
        "token nvapi-abcdefghijklmnopqrstuvwx",
        "gsk_ABCDEFGHIJKLMNOP1234",
        "x-api-key: sk-ant-api03-abcdefghijkl",
        "hf_abcdefghijklmnopqrstu",
        "virtual kl-pub123-abcdefghijklmnopqrstuvwxyz",
    ],
)
def test_scrub_removes_credentials(secret_text: str) -> None:
    out = scrub(f"error: {secret_text} end")
    assert "[REDACTED]" in out
    for frag in ("abcdefghijkl", "1234567890ab", "ABCDEFGHIJKLMNOP"):
        assert frag not in out


def test_scrub_exact_secret_caps_length_and_controls() -> None:
    assert scrub("the key was shortkey99 ok", secrets=["shortkey99"]) == "the key was [REDACTED] ok"
    out = scrub("x" * 10 + "\x00\x07" + "y " * 500)
    assert len(out) <= 300 and "\x00" not in out
    assert scrub(None) == ""


def test_upstream_error_message_is_scrubbed() -> None:
    e = UpstreamError(
        E.AUTH_FAILED, safe_message="bad key sk-abcdefghijklmnopqrstu", provider_code="invalid_api_key"
    )
    assert "sk-abc" not in e.safe_message and "sk-abc" not in str(e)
    assert UpstreamError(E.CANCELLED).safe_message == "cancelled"


def test_retry_after_parsing() -> None:
    assert parse_retry_after("7") == 7
    assert parse_retry_after(" 2.5 ") == 2.5
    assert parse_retry_after("-5") == 0
    assert parse_retry_after("999999") == 3600
    assert parse_retry_after("999999", cap_s=60) == 60
    assert (
        parse_retry_after("nan") is None
        and parse_retry_after("soon") is None
        and parse_retry_after(None) is None
    )
    date = format_datetime(NOW + timedelta(seconds=30), usegmt=True)
    assert parse_retry_after(date, now=NOW) == pytest.approx(30)
    past = format_datetime(NOW - timedelta(seconds=30), usegmt=True)
    assert parse_retry_after(past, now=NOW) == 0


def test_duration_parsing() -> None:
    assert parse_duration("1m30.5s") == pytest.approx(90.5)
    assert parse_duration("250ms") == pytest.approx(0.25)
    assert parse_duration("2h") == 7200
    assert parse_duration("12") == 12
    assert parse_duration("2026-11-26T12:01:00Z", now=NOW) == pytest.approx(60)
    assert parse_duration("garbage") is None


def test_rate_limit_headers_openai_anthropic_and_ms() -> None:
    h = httpx.Headers(
        {
            "X-RateLimit-Limit-Requests": "60",
            "x-ratelimit-remaining-requests": "0",
            "x-ratelimit-reset-requests": "6m0s",
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "10",
            "x-ratelimit-reset-tokens": "250ms",
            "retry-after-ms": "1500",
        }
    )
    info = parse_rate_limit_headers(h)
    assert info is not None
    assert (info.limit_requests, info.remaining_requests, info.reset_requests_s) == (60, 0, 360)
    assert (info.limit_tokens, info.remaining_tokens, info.reset_tokens_s) == (1000, 10, 0.25)
    assert info.retry_after_s == 1.5 and info.source == "provider_reported"
    a = parse_rate_limit_headers(
        httpx.Headers(
            {
                "anthropic-ratelimit-requests-limit": "50",
                "anthropic-ratelimit-requests-remaining": "49",
                "anthropic-ratelimit-requests-reset": "2026-11-26T12:00:10Z",
                "retry-after": "3",
            }
        ),
        now=NOW,
    )
    assert (
        a is not None
        and a.limit_requests == 50
        and a.reset_requests_s == pytest.approx(10)
        and a.retry_after_s == 3
    )
    assert parse_rate_limit_headers(httpx.Headers({"content-type": "x"})) is None


def test_safe_extra_headers_drop_secrets_and_injection() -> None:
    out = safe_extra_headers(
        {
            "Authorization": "x",
            "X-Api-Key": "y",
            "Cookie": "c",
            "X-Title": "ok",
            "Bad Header": "v",
            "X-Inject": "a\r\nb",
            "Host": "evil",
        }
    )
    assert out == {"X-Title": "ok"}
