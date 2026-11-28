"""Scrub the decrypted provider secret from *successful* upstream output before it reaches the client.

Error text was already scrubbed; this covers bodies a key-reflecting (debugging proxy, hostile or
compromised) upstream returns with status 200. Variants removed: the raw secret, its JSON-escaped form,
standard/URL-safe base64 (padded and unpadded) and percent-encoding. Variants shorter than 6 characters are
ignored (too likely to collide with ordinary text).

Streaming: a secret may be split across chunks. Text-bearing delta fields (``content``, ``refusal``, tool
``arguments``) are scrubbed over the concatenated stream: only a suffix that could be the beginning of a
secret variant is held back (usually nothing, so ordinary output is not delayed); it is released, scrubbed,
with the next chunk, when the choice finishes, or when the stream ends. ``id``, ``model``,
``system_fingerprint`` and tool names are scrubbed per chunk.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from urllib.parse import quote

from keyladder.protocol.openai_chat import ChatCompletionChunk

REDACTED = "[REDACTED]"
MIN_VARIANT_LEN = 6


def secret_variants(secret: str) -> list[str]:
    raw = secret.encode("utf-8")
    variants = {
        secret,
        json.dumps(secret)[1:-1],
        base64.b64encode(raw).decode(),
        base64.b64encode(raw).decode().rstrip("="),
        base64.urlsafe_b64encode(raw).decode(),
        base64.urlsafe_b64encode(raw).decode().rstrip("="),
        quote(secret, safe=""),
    }
    return sorted((v for v in variants if len(v) >= MIN_VARIANT_LEN), key=len, reverse=True)


class SecretScrubber:
    def __init__(self, secrets: Iterable[str]) -> None:
        needles: set[str] = set()
        for s in secrets:
            if s:
                needles.update(secret_variants(s))
        self.needles = sorted(needles, key=len, reverse=True)
        self.hold = max((len(n) for n in self.needles), default=1) - 1
        self._pending: dict[tuple[int, str, int], str] = {}

    @property
    def active(self) -> bool:
        return bool(self.needles)

    def text(self, value: str) -> str:
        for n in self.needles:
            if n in value:
                value = value.replace(n, REDACTED)
        return value

    def maybe(self, value: str | None) -> str | None:
        return None if value is None else self.text(value)

    def json_text(self, serialized: str) -> str:
        """Scrub a serialized JSON document (non-stream bodies)."""
        return self.text(serialized)

    # ---------------------------------------------------------------- streaming

    def _stream_field(self, key: tuple[int, str, int], value: str | None, final: bool) -> str | None:
        pending = self._pending.pop(key, "")
        if value is None and not pending:
            return None
        combined = self.text(pending + (value or ""))
        if final or self.hold <= 0:
            return combined
        keep = self._partial_suffix(combined)
        if keep:
            self._pending[key] = combined[-keep:]
            return combined[:-keep]
        return combined

    def _partial_suffix(self, text: str) -> int:
        """Length of the longest suffix of ``text`` that could be the start of a secret variant (held back
        until the next chunk decides). Usually 0, so ordinary output is never delayed."""
        for k in range(min(self.hold, len(text)), 0, -1):
            tail = text[-k:]
            if any(n.startswith(tail) for n in self.needles):
                return k
        return 0

    def chunk(self, chunk: ChatCompletionChunk) -> ChatCompletionChunk:
        if not self.needles:
            return chunk
        c = chunk.model_copy(deep=True)
        c.id = self.text(c.id)
        c.model = self.text(c.model)
        if c.system_fingerprint is not None:
            c.system_fingerprint = self.text(c.system_fingerprint)
        for choice in c.choices:
            final = choice.finish_reason is not None
            d = choice.delta
            d.content = self._stream_field((choice.index, "content", 0), d.content, final)
            d.refusal = self._stream_field((choice.index, "refusal", 0), d.refusal, final)
            for tc in d.tool_calls or []:
                if tc.id is not None:
                    tc.id = self.text(tc.id)
                if tc.function is not None:
                    tc.function.name = self.maybe(tc.function.name)
                    key = (choice.index, "tool", tc.index)
                    tc.function.arguments = self._stream_field(key, tc.function.arguments, final)
            if final:
                self._flush_choice_into(choice.index, d)
        return c

    def _flush_choice_into(self, index: int, delta: object) -> None:
        for key in [k for k in self._pending if k[0] == index]:
            rest = self._pending.pop(key)
            if not rest:
                continue
            if key[1] == "content":
                delta.content = (delta.content or "") + rest  # type: ignore[attr-defined]
            elif key[1] == "refusal":
                delta.refusal = (delta.refusal or "") + rest  # type: ignore[attr-defined]
            else:
                for tc in delta.tool_calls or []:  # type: ignore[attr-defined]
                    if tc.index == key[2] and tc.function is not None:
                        tc.function.arguments = (tc.function.arguments or "") + rest

    def flush(self, template: ChatCompletionChunk | None) -> ChatCompletionChunk | None:
        """A final chunk carrying held-back text (stream ended without a finish reason), or ``None``."""
        if template is None or not any(self._pending.values()):
            self._pending.clear()
            return None
        from keyladder.protocol.openai_chat import (
            ChoiceDelta,
            ChunkChoice,
            ToolCallDelta,
            ToolCallFunctionDelta,
        )

        choices: dict[int, ChunkChoice] = {}
        for (index, field, tool_index), rest in sorted(self._pending.items()):
            if not rest:
                continue
            choice = choices.setdefault(index, ChunkChoice(index=index, delta=ChoiceDelta()))
            if field == "content":
                choice.delta.content = (choice.delta.content or "") + rest
            elif field == "refusal":
                choice.delta.refusal = (choice.delta.refusal or "") + rest
            else:
                choice.delta.tool_calls = [
                    *(choice.delta.tool_calls or []),
                    ToolCallDelta(index=tool_index, function=ToolCallFunctionDelta(arguments=rest)),
                ]
        self._pending.clear()
        return ChatCompletionChunk(
            id=self.text(template.id),
            created=template.created,
            model=self.text(template.model),
            choices=list(choices.values()),
        )
