"""Incremental Server-Sent Events codec.

Decoder: bytes in (arbitrarily fragmented), events out. Follows the WHATWG event-stream parsing rules:

* line terminators CRLF, LF or CR (a CR at the end of a chunk is held until the next byte arrives);
* a UTF-8 BOM at stream start is ignored; partial UTF-8 sequences across chunks are buffered;
  invalid UTF-8 is replaced with U+FFFD (never raises);
* ``:comment`` lines (keepalives) are ignored but counted in ``comments_seen``;
* ``data:`` lines accumulate, joined by ``\\n``; ``event:``, ``id:`` and ``retry:`` are honoured;
  a single space after the colon is stripped; unknown fields are ignored;
* an event is dispatched on a blank line; if the data buffer is empty nothing is dispatched.

Leniency (documented): ``close()`` dispatches a final event that was not terminated by a blank line if
it carries data, because some upstreams end the stream right after ``data: [DONE]``.

Safety and performance: the decoder is linear in input size. Each ``feed`` scans only the new text
(``re.finditer`` over the chunk) and keeps a pending partial line as a list of pieces, so one very long
line delivered in many small reads costs O(n), not O(n^2). A pending line or an event's data larger than
``max_event_bytes`` **UTF-8 bytes** raises ``SSEError`` as soon as the limit is crossed (at most one chunk
beyond the limit is ever buffered). The default (4 MiB) leaves room for hosts that send a whole tool call
(e.g. a file written by a coding agent) in one chunk.
"""

from __future__ import annotations

import codecs
import json
import re
from dataclasses import dataclass
from typing import Any

DONE_DATA = "[DONE]"
DEFAULT_MAX_EVENT_BYTES = 4 * 1024 * 1024
_LINE_END = re.compile(r"\r\n|\r|\n")


class SSEError(ValueError):
    """The event stream violates a safety limit."""


@dataclass(frozen=True, slots=True)
class SSEEvent:
    data: str
    event: str | None = None
    id: str | None = None
    retry: int | None = None

    @property
    def is_done(self) -> bool:
        return self.data.strip() == DONE_DATA

    def json(self) -> Any:
        return json.loads(self.data)


class SSEDecoder:
    def __init__(self, *, max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._parts: list[str] = []
        self._parts_bytes = 0
        self._pending_cr = False
        self._started = False
        self._data: list[str] = []
        self._data_len = 0
        self._event: str | None = None
        self._id: str | None = None
        self._last_id: str | None = None
        self._retry: int | None = None
        self._max = max_event_bytes
        self.comments_seen = 0
        self.closed = False

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        if self.closed:
            raise SSEError("decoder is closed")
        text = self._utf8.decode(chunk, final=False)
        return self._feed_text(text)

    def close(self) -> list[SSEEvent]:
        """Signal end of stream; returns any final event (see module docstring for leniency)."""
        if self.closed:
            return []
        text = self._utf8.decode(b"", final=True)
        events = self._feed_text(text)
        self.closed = True
        if self._pending_cr:
            self._pending_cr = False
        if self._parts:
            line = "".join(self._parts)
            self._parts, self._parts_bytes = [], 0
            self._process_line(line, events)
        if self._data:
            events.append(self._build_event())
        self._reset_event()
        return events

    # -- internals ------------------------------------------------------------------------------------

    def _feed_text(self, text: str) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        if not text:
            return events
        if not self._started:
            self._started = True
            if text.startswith("﻿"):
                text = text[1:]
        if self._pending_cr:
            self._pending_cr = False
            if text.startswith("\n"):
                text = text[1:]
        pos = 0
        n = len(text)
        for m in _LINE_END.finditer(text):
            seg = text[pos : m.start()]
            if self._parts:
                self._check_size(self._parts_bytes + len(seg.encode("utf-8")), "line")
                line = "".join(self._parts) + seg
                self._parts, self._parts_bytes = [], 0
            else:
                line = seg
            if m.group() == "\r" and m.end() == n:
                self._pending_cr = True  # a following "\n" in the next chunk belongs to this CR
            self._process_line(line, events)
            pos = m.end()
        if pos < n:
            rest = text[pos:]
            self._parts.append(rest)
            self._parts_bytes += len(rest.encode("utf-8"))
            self._check_size(self._parts_bytes, "line")
        return events

    def _check_size(self, size: int, what: str) -> None:
        if size > self._max:
            raise SSEError(f"SSE {what} exceeds {self._max} bytes")

    def _process_line(self, line: str, events: list[SSEEvent]) -> None:
        if line == "":
            if self._data:
                events.append(self._build_event())
            self._reset_event()
            return
        if line.startswith(":"):
            self.comments_seen += 1
            return
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data_len += len(value.encode("utf-8")) + 1
            self._check_size(self._data_len, "event")
            self._data.append(value)
        elif field == "event":
            self._event = value
        elif field == "id":
            if "\x00" not in value:
                self._id = value
        elif field == "retry" and value.isascii() and value.isdigit() and len(value) <= 10:
            self._retry = int(value)
        # unknown fields are ignored per spec

    def _build_event(self) -> SSEEvent:
        if self._id is not None:
            self._last_id = self._id
        return SSEEvent(
            data="\n".join(self._data), event=self._event or None, id=self._last_id, retry=self._retry
        )

    def _reset_event(self) -> None:
        self._data = []
        self._data_len = 0
        self._event = None
        self._id = None
        self._retry = None


def decode_all(chunks: list[bytes] | tuple[bytes, ...]) -> list[SSEEvent]:
    """Convenience: decode a complete stream given as chunks."""
    dec = SSEDecoder()
    out: list[SSEEvent] = []
    for c in chunks:
        out.extend(dec.feed(c))
    out.extend(dec.close())
    return out


# --------------------------------------------------------------------------------------------------------
# Encoder
# --------------------------------------------------------------------------------------------------------


def _check_field(value: str, name: str) -> None:
    if "\n" in value or "\r" in value:
        raise ValueError(f"SSE {name} must not contain line breaks")


def encode_event(
    data: str, *, event: str | None = None, id: str | None = None, retry: int | None = None
) -> bytes:
    """Encode one event. Multi-line ``data`` becomes several ``data:`` lines (lossless round trip)."""
    lines: list[str] = []
    if event is not None:
        _check_field(event, "event")
        lines.append(f"event: {event}")
    if id is not None:
        _check_field(id, "id")
        lines.append(f"id: {id}")
    if retry is not None:
        lines.append(f"retry: {int(retry)}")
    normalized = data.replace("\r\n", "\n").replace("\r", "\n")
    for part in normalized.split("\n"):
        lines.append(f"data: {part}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def encode_json(obj: Any, *, event: str | None = None) -> bytes:
    return encode_event(json.dumps(obj, separators=(",", ":"), ensure_ascii=False), event=event)


def encode_comment(text: str = "") -> bytes:
    """Keepalive / comment line (ignored by clients)."""
    _check_field(text, "comment")
    return f": {text}\n\n".encode() if text else b":\n\n"


DONE_BYTES = b"data: [DONE]\n\n"
