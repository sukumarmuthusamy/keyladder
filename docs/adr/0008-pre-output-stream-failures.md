# ADR 0008: Stream failures before any client-visible output may fall back

Status: accepted (2026-11-27)

## Context
Architecture §6 says `malformed_response` falls back "non-streaming only". In practice a streaming
upstream can fail before it produces anything the client would see: a malformed first event, an
`overloaded_error` right after Anthropic's `message_start`, or an empty stream.

## Decision
A stream is committed only when the first chunk carrying content or tool-call data is forwarded to the
client. Content-free chunks (role-only deltas, `message_start`) are held back. Any failure before
commitment is treated like the equivalent non-streaming failure and may fall back to the next
candidate. Any failure after commitment is `stream_interrupted`, never retried or replayed elsewhere,
and the client receives an explicit error event.

## Consequences
Clients never see output from two different models in one response, and transient failures at the
start of a stream are still recoverable.
