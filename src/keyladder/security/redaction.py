"""Secret redaction for logs and stored error text.

* :func:`redact_secrets` is a best-effort scrubber for known credential shapes (OpenAI/Anthropic/
  OpenRouter ``sk-…``, Google ``AIza…``, Groq ``gsk_…``, NVIDIA ``nvapi-…``, Hugging Face ``hf_…``,
  Keyladder ``kl-…``, ``Bearer …``, ``key=…``-style assignments) plus any exact secrets passed in. It is
  applied to upstream error text before storage and to every log message.
* :class:`RedactingFilter` is an allowlist log filter: only standard ``LogRecord`` attributes and the
  structured fields in :data:`ALLOWED_LOG_FIELDS` survive; messages and exception text are scrubbed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

REDACTED = "[REDACTED]"

_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"kl-[0-9a-z]{10}-[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"),
    re.compile(r"sk-or-[A-Za-z0-9_-]{8,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"gsk_[A-Za-z0-9]{16,}"),
    re.compile(r"nvapi-[A-Za-z0-9_-]{16,}"),
    re.compile(r"hf_[A-Za-z0-9]{16,}"),
    re.compile(r"xai-[A-Za-z0-9]{16,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}"),
]
_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|x-api-key|access[_-]?token|auth[_-]?token|secret|password|authorization|key)"
    r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;&}]{6,})"
)

ALLOWED_LOG_FIELDS = frozenset(
    {
        "event",
        "request_id",
        "method",
        "path",
        "status",
        "duration_ms",
        "error_code",
        "provider",
        "credential_id",
        "model",
        "project_id",
        "key_id",
        "attempt",
        "outcome",
        "count",
        "revision",
        "kek_id",
        "host",
        "port",
    }
)

# Database driver loggers print statements *with bound parameters* (password hashes, token digests,
# ciphertexts, trace JSON) at DEBUG/INFO. They are pinned to WARNING and, as a second layer, their records
# below WARNING are dropped by the filter whatever level someone sets later (review I1).
QUIET_LOGGERS = ("aiosqlite", "asyncpg", "sqlalchemy")


def is_quiet_logger_record(record: logging.LogRecord) -> bool:
    name = record.name
    return record.levelno < logging.WARNING and any(
        name == quiet or name.startswith(quiet + ".") for quiet in QUIET_LOGGERS
    )


def pin_quiet_loggers() -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


_STANDARD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with known secret shapes and the given exact secrets replaced."""
    if not text:
        return text
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return _ASSIGNMENT.sub(lambda m: m.group(1) + REDACTED, text)


def redact_for_storage(
    text: str | None, *, limit: int = 500, extra_secrets: Iterable[str] = ()
) -> str | None:
    """Redact and truncate upstream-provided text before it is stored or shown."""
    if text is None:
        return None
    cleaned = redact_secrets(text, extra_secrets)
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


class RedactingFilter(logging.Filter):
    """Allowlist structured fields and scrub every message (attach to handlers)."""

    def __init__(self, allowed_fields: frozenset[str] = ALLOWED_LOG_FIELDS) -> None:
        super().__init__()
        self._allowed = allowed_fields

    def filter(self, record: logging.LogRecord) -> bool:
        if is_quiet_logger_record(record):
            return False
        try:
            message = record.getMessage()
        except Exception:  # malformed format args: never fail logging, never echo args
            message = str(record.msg)
        record.msg = redact_secrets(message)
        record.args = None
        if record.exc_info:
            formatter = logging.Formatter()
            record.exc_text = redact_secrets(formatter.formatException(record.exc_info))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact_secrets(record.stack_info)
        for attr in list(record.__dict__):
            if attr in _STANDARD_ATTRS or attr.startswith("_"):
                continue
            if attr not in self._allowed:
                del record.__dict__[attr]
            else:
                value = record.__dict__[attr]
                if isinstance(value, str):
                    record.__dict__[attr] = redact_secrets(value)
        return True
