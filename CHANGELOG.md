# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

First public development version. Nothing has been released yet.

### Added

- **Gateway and API**
  - OpenAI-compatible gateway, with `/v1/chat/completions` (streaming, tools, JSON mode), `/v1/embeddings`
    and `/v1/models`, plus the Anthropic Messages API at `/v1/messages`.
  - A generic OpenAI-compatible adapter with built-in provider profiles, a native Anthropic adapter, and a
    plugin entry point for third-party adapters.
- **Routing and limits**
  - Credentials ordered on a strict priority ladder across providers. Routes can also use round-robin,
    weighted, latency, cost or reliability strategies.
  - Quota pools, so several keys on one provider account share its limits.
  - Limits on requests, tokens, cost and concurrency, admitted atomically before every upstream call on
    SQLite and PostgreSQL, with protected reserves.
  - Paid usage off by default; a free request never falls back to a paid model unless the route allows it.
  - Capability-aware routing (tools, JSON schema, vision, streaming, context window, max output).
  - Error-class-specific fallback, cooldowns and circuit breakers. No replay after a stream has sent
    output.
  - Routing configuration is cached per process behind a database config version, so changes still apply
    on the next request in every process.
- **Security**
  - Envelope-encrypted provider secrets, with master-key rotation.
  - Hashed virtual keys scoped to projects.
  - Owner sign-in with a first-run setup token, Argon2id, CSRF tokens, Origin checks and login throttling.
  - Successful upstream responses are scrubbed of the provider key.
- **Dashboard:** provider ladder, pools, models, routes, limits, projects and keys, a routing simulator, a
  playground, usage, traces, deployment health, audit, settings, backup and an Eval Lab.
- **Evaluation:** an evaluation lab (`keyladder eval`) with versioned synthetic scenarios, and a
  comparison benchmark (`keyladder bench`).
- **Live checks:** `keyladder live-check`, a no-cost key validation, with opt-in, capped capability
  probes on free models.
- **Live validation (2026-11-30):** checked against real free-tier keys for Groq, Gemini (two separate
  accounts), NVIDIA, OpenRouter and Cloudflare. Capabilities confirmed live are marked `verified` in the
  catalog. Results: [docs/live-validation-results.md](docs/live-validation-results.md).
  - `KEYLADDER_UPSTREAM_PROXY` and `KEYLADDER_UPSTREAM_CA_BUNDLE` for reaching providers through an
    explicit proxy.
  - Provider URL variables such as Cloudflare's account ID, set in the dashboard or with
    `KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID`.
  - `examples/free-tier-ladder.yaml`, a free-tier configuration with per-account limits.
  - Fixes found by the live run:
    - the model catalog was refreshed from the providers' own listings;
    - Gemini's `models/` id prefix is stripped;
    - Cloudflare uses its own key-check and model-list endpoints;
    - live-check gives reasoning models enough output tokens and only records "unsupported" on an
      explicit rejection;
    - Gemini's "no longer available to new users" 404 is treated as a missing model.
- **Operations:** a Docker image, a compose file with optional PostgreSQL and mock profiles, backups and
  restore, and a CLI for configuration import/export.
