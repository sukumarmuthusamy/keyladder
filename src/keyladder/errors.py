"""Stable error codes and client-facing error envelopes.

Every error that leaves the process is a :class:`GatewayError` rendered either as an OpenAI-style
envelope (``{"error": {"message", "type", "code", "param", "request_id", "retryable"}}``) or an
Anthropic-style envelope (``{"type": "error", "error": {"type", "message", "retryable"}, "request_id"}``).
``retryable`` says whether the same request may succeed later without changes (a Keyladder extension).
Messages are written for clients: they never contain secrets, stack traces, SQL or raw upstream bodies.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

Envelope = Literal["openai", "anthropic"]


class ErrorCode(StrEnum):
    """Known stable error codes. Other modules may use additional snake_case codes."""

    # generic / request
    invalid_request = "invalid_request"
    request_too_large = "request_too_large"
    invalid_host = "invalid_host"
    not_found = "not_found"
    method_not_allowed = "method_not_allowed"
    conflict = "conflict"
    internal_error = "internal_error"
    service_unavailable = "service_unavailable"
    # auth (control plane)
    authentication_required = "authentication_required"
    invalid_credentials = "invalid_credentials"
    session_expired = "session_expired"
    csrf_failed = "csrf_failed"
    origin_rejected = "origin_rejected"
    login_throttled = "login_throttled"
    setup_token_invalid = "setup_token_invalid"  # noqa: S105
    setup_already_complete = "setup_already_complete"
    weak_password = "weak_password"  # noqa: S105
    api_key_not_allowed = "api_key_not_allowed"
    tls_required = "tls_required"
    # auth (data plane)
    invalid_api_key = "invalid_api_key"
    api_key_expired = "api_key_expired"
    api_key_revoked = "api_key_revoked"
    permission_denied = "permission_denied"
    # secrets / storage
    master_key_missing = "master_key_missing"
    master_key_mismatch = "master_key_mismatch"
    master_key_rotated = "master_key_rotated"
    secret_decrypt_failed = "secret_decrypt_failed"  # noqa: S105
    credential_tester_unavailable = "credential_tester_unavailable"
    catalog_unavailable = "catalog_unavailable"
    # data plane (used by routing / admission)
    model_not_found = "model_not_found"
    model_not_served = "model_not_served"
    endpoint_not_allowed = "endpoint_not_allowed"
    publish_checks_failed = "publish_checks_failed"
    route_disabled = "route_disabled"
    no_eligible_candidates = "no_eligible_candidates"
    capability_unsupported = "capability_unsupported"
    context_too_long = "context_too_long"
    rate_limited = "rate_limited"
    quota_exceeded = "quota_exceeded"
    budget_exceeded = "budget_exceeded"
    paid_usage_disabled = "paid_usage_disabled"
    kill_switch_active = "kill_switch_active"
    admission_unavailable = "admission_unavailable"
    upstream_error = "upstream_error"
    upstream_timeout = "upstream_timeout"
    upstream_unavailable = "upstream_unavailable"
    all_attempts_failed = "all_attempts_failed"
    content_filtered = "content_filtered"


_OPENAI_TYPES: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    405: "invalid_request_error",
    409: "conflict_error",
    413: "invalid_request_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
}
_ANTHROPIC_TYPES: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    405: "invalid_request_error",
    409: "invalid_request_error",
    413: "request_too_large",
    422: "invalid_request_error",
    429: "rate_limit_error",
    503: "overloaded_error",
    529: "overloaded_error",
}


class GatewayError(Exception):
    """An error with a stable code, an HTTP status and a client-safe message."""

    def __init__(
        self,
        code: str | ErrorCode,
        message: str,
        http_status: int = 400,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
        param: str | None = None,
        details: list[dict[str, Any]] | None = None,
    ) -> None:
        code_str = str(code)
        if not _CODE_RE.fullmatch(code_str):
            raise ValueError(f"error code must be snake_case: {code_str!r}")
        if not 400 <= http_status <= 599:
            raise ValueError(f"http_status must be 4xx/5xx: {http_status}")
        super().__init__(message)
        self.code = code_str
        self.message = message
        self.http_status = http_status
        self.retryable = retryable
        self.retry_after = retry_after
        self.param = param
        self.details = details

    def __repr__(self) -> str:
        return f"GatewayError(code={self.code!r}, http_status={self.http_status}, message={self.message!r})"

    def headers(self) -> dict[str, str]:
        if self.retry_after is not None and self.retry_after >= 0:
            return {"retry-after": str(max(1, round(self.retry_after)))}
        return {}

    def openai_body(self, request_id: str | None) -> dict[str, Any]:
        error: dict[str, Any] = {
            "message": self.message,
            "type": openai_type_for(self.http_status),
            "code": self.code,
            "param": self.param,
            "request_id": request_id,
            "retryable": self.retryable,
        }
        if self.details:
            error["details"] = self.details
        return {"error": error}

    def anthropic_body(self, request_id: str | None) -> dict[str, Any]:
        return {
            "type": "error",
            "error": {
                "type": anthropic_type_for(self.http_status),
                "message": self.message,
                "retryable": self.retryable,
            },
            "request_id": request_id,
        }

    def body(self, envelope: Envelope, request_id: str | None) -> dict[str, Any]:
        if envelope == "anthropic":
            return self.anthropic_body(request_id)
        return self.openai_body(request_id)


def openai_type_for(status: int) -> str:
    if status in _OPENAI_TYPES:
        return _OPENAI_TYPES[status]
    return "api_error" if status >= 500 else "invalid_request_error"


def anthropic_type_for(status: int) -> str:
    if status in _ANTHROPIC_TYPES:
        return _ANTHROPIC_TYPES[status]
    return "api_error" if status >= 500 else "invalid_request_error"


def envelope_for_path(path: str) -> Envelope:
    """Anthropic-style envelope for the Anthropic-compatible endpoint, OpenAI-style elsewhere."""
    if path == "/v1/messages" or path.startswith("/v1/messages/"):
        return "anthropic"
    return "openai"


# Convenience constructors used across the control plane.
def not_found(resource: str) -> GatewayError:
    return GatewayError(ErrorCode.not_found, f"{resource} not found", 404)


def conflict(message: str) -> GatewayError:
    return GatewayError(ErrorCode.conflict, message, 409)


def invalid(message: str, *, param: str | None = None) -> GatewayError:
    return GatewayError(ErrorCode.invalid_request, message, 400, param=param)


def internal_error() -> GatewayError:
    return GatewayError(ErrorCode.internal_error, "internal server error", 500)
