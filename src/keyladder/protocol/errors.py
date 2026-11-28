"""Protocol-level validation errors (client-facing, never contain secrets).

These are raised while validating or translating a client request/response. The API layer maps them to
OpenAI-style (``{"error": {...}}``) or Anthropic-style (``{"type": "error", ...}``) envelopes.
"""

from __future__ import annotations

from typing import Literal

ProtocolErrorCode = Literal[
    "invalid_request",
    "unsupported_parameter",
    "unsupported_feature",
    "request_too_large",
    "translation_failed",
]


class ProtocolError(Exception):
    """A client request (or an upstream payload being translated) violates the supported protocol subset."""

    def __init__(
        self,
        code: ProtocolErrorCode,
        message: str,
        *,
        param: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code: ProtocolErrorCode = code
        self.message = message
        self.param = param
        if http_status is None:
            http_status = 413 if code == "request_too_large" else 400
        self.http_status = http_status

    def __repr__(self) -> str:
        return f"ProtocolError(code={self.code!r}, param={self.param!r}, message={self.message!r})"


class TranslationError(ProtocolError):
    """An upstream payload could not be translated into the client's protocol (e.g. invalid tool JSON)."""

    def __init__(self, message: str, *, param: str | None = None) -> None:
        super().__init__("translation_failed", message, param=param, http_status=502)
