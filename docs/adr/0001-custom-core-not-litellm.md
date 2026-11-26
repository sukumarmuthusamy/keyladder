# ADR 0001: Build a small custom gateway core instead of wrapping LiteLLM

Status: accepted (2026-11-26)

## Context
LiteLLM is the most complete open-source LLM proxy and covers far more providers than we will.
Keyladder's core promises are different: per-credential priority ladders across providers, shared
quota pools, protected reserves, and admission that is atomic *before* an upstream call is made.

Evidence considered:
- LiteLLM records usage after a request succeeds; concurrent requests can exceed TPM/RPM limits
  (BerriAI/litellm issue #18730, closed as not planned in 2026). Reserved capacity per priority
  exists only in the enterprise edition.
- LiteLLM had two PyPI supply-chain incidents in 2026 (malicious 1.82.7/1.82.8 in March, and a
  report of a compromised 1.107.0 in October). Depending on it would put a very large, fast-moving
  dependency tree inside the process that holds every provider credential.
- Almost every provider we target exposes an OpenAI-compatible Chat Completions endpoint. The
  differences that matter (parameter quirks, usage reporting, error bodies, rate-limit headers) are
  small enough to describe as data in a provider profile.

## Decision
Implement our own adapters: one generic OpenAI-compatible adapter configured by per-provider
profiles, plus a native Anthropic Messages adapter. Use mature libraries for everything that is not
gateway logic (FastAPI, Pydantic, SQLAlchemy, httpx, cryptography, argon2-cffi).

## Consequences
- Fewer providers at launch than LiteLLM; each one we list is implemented and mock-tested, with live
  verification tracked separately.
- The admission/routing invariants are ours to test and we can prove them.
- Adding a provider that speaks the OpenAI protocol is a YAML profile; anything else is a plugin.
