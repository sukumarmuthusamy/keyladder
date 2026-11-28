"""Logging configuration: one stream handler with the allowlist redaction filter."""

from __future__ import annotations

import logging
import sys

from keyladder.security.redaction import ALLOWED_LOG_FIELDS, RedactingFilter, pin_quiet_loggers

_HANDLER_NAME = "keyladder"


class KeyValueFormatter(logging.Formatter):
    """``<time> <LEVEL> <logger>: <message> key=value ...`` with only allowlisted structured fields."""

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = [f"{k}={record.__dict__[k]}" for k in sorted(ALLOWED_LOG_FIELDS) if k in record.__dict__]
        return f"{base} {' '.join(extras)}" if extras else base


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler.get_name() == _HANDLER_NAME:
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name(_HANDLER_NAME)
    handler.addFilter(RedactingFilter())
    handler.setFormatter(KeyValueFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(level)
    # Never let database drivers log SQL parameters, even with KEYLADDER_LOG_LEVEL=DEBUG (review I1).
    pin_quiet_loggers()
    # uvicorn's access log includes query strings; Keyladder logs requests itself (path only).
    logging.getLogger("uvicorn.access").disabled = True
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
