"""Opt-in content capture: the request messages and the response text of a trace, for debugging.

Off by default (``app_settings.content_capture``). When the owner turns it on:

* what is stored: the client's ``messages`` (plus the Anthropic ``system`` prompt) and the response text
  (assistant content and tool-call names and arguments) of ``/v1/chat/completions``, ``/v1/messages`` and the
  playground. Embeddings inputs and outputs are never captured;
* where: one ``trace_contents`` row per trace, separate from the metadata-only trace, never part of a
  trace/audit export, a backup (``services/backup.py`` skips the table), the config export or eval reports;
* scrubbing, before anything is written: every known provider credential secret (all stored credentials,
  with their JSON-escaped, base64 and percent-encoded variants), the caller's virtual key, and the known
  secret shapes of :func:`keyladder.security.redaction.redact_secrets` (``sk-…``, ``AIza…``, ``kl-…``,
  ``Bearer …``, ``api_key=…``) are replaced with ``[REDACTED]``. Scrubbing happens before truncation;
* size: each part is capped at :data:`MAX_CHARS` characters (``truncated`` is set);
* retention: ``content_capture_retention_hours`` (default 24 h). The reconciler deletes expired rows on
  every pass; ``POST /admin/api/content/purge`` deletes them all at once. Deleting a trace deletes its
  content (``ON DELETE CASCADE``).

Raw content only ever lives in memory for the duration of the request.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.db.models import TraceContent
from keyladder.security.redaction import redact_secrets
from keyladder.services.inference_scrub import SecretScrubber

if TYPE_CHECKING:
    from keyladder.protocol.openai_chat import ChatCompletion, ChatCompletionChunk

#: cap (characters) for the serialized request messages and for the response text, each
MAX_CHARS = 64_000
#: raw response text held in memory while streaming (scrubbed and cut to MAX_CHARS at the end)
_MAX_RAW = MAX_CHARS * 2
DEFAULT_RETENTION_HOURS = 24
TRUNCATION_MARK = "…[truncated]"


def make_scrubber(secrets: Iterable[str]) -> Callable[[str], str]:
    """Exact secrets (and their encoded variants) first, then the known secret shapes."""
    exact = SecretScrubber([s for s in secrets if s])

    def scrub(text: str) -> str:
        return redact_secrets(exact.text(text))

    return scrub


def _cut(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_CHARS:
        return text, False
    return text[: MAX_CHARS - len(TRUNCATION_MARK)] + TRUNCATION_MARK, True


class ContentCapture:
    """Collects one request's content in memory; :meth:`row` scrubs and builds the stored row."""

    def __init__(self, *, secrets: Iterable[str], ttl: timedelta) -> None:
        self._secrets = [s for s in secrets if s]
        self.ttl = ttl
        self._request: list[Any] | None = None
        self._response: list[str] = []
        self._response_len = 0
        self._response_cut = False

    # ---------------------------------------------------------------- collection

    def set_request(self, body: Any) -> None:
        """Take the messages (and an Anthropic ``system`` prompt) from the client's raw JSON body."""
        if not isinstance(body, dict):
            return
        messages = body.get("messages")
        items: list[Any] = []
        system = body.get("system")
        if system is not None:
            items.append({"role": "system", "content": system})
        if isinstance(messages, list):
            items.extend(messages)
        self._request = items or None

    def add_response_text(self, text: str | None) -> None:
        if not text or self._response_cut:
            return
        room = _MAX_RAW - self._response_len
        if len(text) > room:
            text = text[:room]
            self._response_cut = True
        self._response.append(text)
        self._response_len += len(text)

    def add_completion(self, completion: ChatCompletion) -> None:
        for choice in completion.choices:
            message = choice.message
            self.add_response_text(message.content)
            self.add_response_text(message.refusal)
            for call in message.tool_calls or []:
                fn = call.function
                self.add_response_text(f"\n[tool_call {fn.name}] {fn.arguments or ''}")

    def add_chunk(self, chunk: ChatCompletionChunk) -> None:
        for choice in chunk.choices:
            delta = choice.delta
            self.add_response_text(delta.content)
            self.add_response_text(delta.refusal)
            for call in delta.tool_calls or []:
                fn = call.function
                if fn is None:
                    continue
                if fn.name:
                    self.add_response_text(f"\n[tool_call {fn.name}] ")
                if fn.arguments:
                    self.add_response_text(fn.arguments)

    # ---------------------------------------------------------------- storage

    def scrubbed(self, extra_secrets: Iterable[str] = ()) -> tuple[list[Any] | None, str | None, bool]:
        """``(request_messages, response_text, truncated)``, scrubbed then cut."""
        scrub = make_scrubber([*self._secrets, *extra_secrets])
        truncated = self._response_cut
        messages: list[Any] | None = None
        if self._request is not None:
            serialized = scrub(json.dumps(self._request, ensure_ascii=False, default=str))
            cut, was_cut = _cut(serialized)
            truncated = truncated or was_cut
            if was_cut:
                messages = [{"role": "keyladder", "content": cut}]
            else:
                try:
                    parsed = json.loads(serialized)
                except ValueError:  # defensive: redaction never breaks JSON, but never store garbage
                    parsed = [{"role": "keyladder", "content": serialized}]
                messages = parsed if isinstance(parsed, list) else [parsed]
        response: str | None = None
        if self._response:
            response, was_cut = _cut(scrub("".join(self._response)))
            truncated = truncated or was_cut
        return messages, response, truncated

    def row(
        self, request_id: str, *, created_at: datetime, extra_secrets: Iterable[str] = ()
    ) -> TraceContent | None:
        messages, response, truncated = self.scrubbed(extra_secrets)
        if messages is None and response is None:
            return None
        return TraceContent(
            request_id=request_id,
            created_at=created_at,
            expires_at=created_at + self.ttl,
            request_messages=messages,
            response_text=response,
            truncated=truncated,
        )


async def purge_expired(db: AsyncSession, now: datetime) -> int:
    result = await db.execute(delete(TraceContent).where(TraceContent.expires_at < now))
    return int(getattr(result, "rowcount", 0) or 0)


async def purge_all(db: AsyncSession) -> int:
    result = await db.execute(delete(TraceContent))
    return int(getattr(result, "rowcount", 0) or 0)
