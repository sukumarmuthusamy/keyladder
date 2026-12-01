# ADR 0005: Capability states and strict filtering

Status: accepted (2026-11-26); amended by [ADR 0011](0011-verified-upstream-vs-on-this-install.md) (2026-11-30)

## Decision
Each model capability has a state: `verified` (a probe passed), `documented` (vendor docs say so),
`inferred`, `unknown`, `unsupported`. A request's required capabilities are derived from its content
(tools, tool_choice, parallel tool calls, JSON mode, JSON schema, streaming, image input, reasoning
controls, context size). A candidate is eligible only if each required capability is `verified` or
`documented`; routes may opt into accepting `inferred`/`unknown`. `unsupported` always rejects.
Filtering happens before ranking, and every rejection is recorded with a reason code.

## Consequences
A tool-calling request is never silently routed to a text-only model. ~~A shipped catalog can never
claim `verified`; only probes run by the owner can.~~ *Amended by ADR 0011:* `verified` always means a
recorded live probe passed. The catalog may ship it only with the maintainers' dated `live_probe`
(source `catalog:live_probe`), which is kept distinct from a probe on this install (source `live_probe`).
