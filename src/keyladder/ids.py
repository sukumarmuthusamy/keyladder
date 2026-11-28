"""Identifier generation: ULIDs (time-sortable, 26 chars Crockford base32) and request ids."""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime

from keyladder.clock import Clock, SystemClock

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_lock = threading.Lock()
_last_ms = -1
_last_rand = 0

ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
REQUEST_ID_PREFIX = "req_"
# Client-supplied correlation ids are accepted only if they match this conservative pattern.
SAFE_CLIENT_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")

_system_clock = SystemClock()


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_ulid(clock: Clock | None = None, *, at: datetime | None = None) -> str:
    """Return a new ULID. Monotonic within the same millisecond in this process."""
    global _last_ms, _last_rand
    when = at if at is not None else (clock or _system_clock).now()
    ms = int(when.timestamp() * 1000)
    with _lock:
        if ms <= _last_ms:
            ms = _last_ms
            rand = (_last_rand + 1) & ((1 << 80) - 1)
        else:
            rand = int.from_bytes(os.urandom(10), "big")
        _last_ms, _last_rand = ms, rand
    return _encode(ms, 10) + _encode(rand, 16)


def new_request_id(clock: Clock | None = None) -> str:
    return REQUEST_ID_PREFIX + new_ulid(clock)


def is_safe_client_request_id(value: str) -> bool:
    return bool(SAFE_CLIENT_REQUEST_ID_RE.fullmatch(value))
