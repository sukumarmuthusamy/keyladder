# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Documentation

- The README's quick start starts with the released package: `uvx keyladder`, `pip install keyladder` or the
  `ghcr.io/sukumarmuthusamy/keyladder` image, none of which needs Node.js.

### Fixed

- PyPI page: the license badge kept a relative link, and two folder links went to GitHub URLs that answer
  400. All links on the page are now absolute, and a test applies the PyPI rewrite rules to the README to
  keep it that way. The PyPI page changes with the next release.

## [0.1.2] - 2026-12-02

First public release. Pre-1.0: configuration and APIs may still change between minor versions.

The `v0.1.0` and `v0.1.1` tags were never released: the release checks stopped both before anything was
published. 0.1.0's wheel had no dashboard (the built dashboard was missing from the sdist the wheel is made
from). 0.1.1's image failed the vulnerability scan on Debian packages that had fixes. 0.1.2 fixes both: the
image now applies Debian security updates. It also makes backups of the same data byte-identical (zip
entries carry the backup's time), and a manual release creates its tag only when it succeeds.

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
  - Route drafts: edit, compare with the published version, dry-run ("Simulate draft") and publish with a
    required comment. All four synthetic checks (plain chat, tool calling, strict JSON, streaming) must pass;
    a route that is narrow on purpose can waive the ones it cannot pass, and the waiver is audited
    (ADR 0010). `keyladder apply` still publishes directly.
  - `reasoning` and `exact` presets, `filters.require_capabilities`, and a per-request cost ceiling
    (`max_cost_micro_usd`) on routes and virtual keys.
  - Virtual keys can be scoped to endpoints (`allowed_endpoints`).
  - Errors carry `error.retryable`; responses carry `x-keyladder-route-version`; a known model with no
    serving credential answers `model_not_served` with what to add.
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
  - Backups are encrypted (format v3, `.klbak`: AES-256-GCM with a per-file key derived from the master
    key, around the HMAC-authenticated archive). Older unencrypted `.zip` backups still restore, with a
    warning. `keyladder backup --keep N` prunes older automatic backups.
  - [docs/operations.md](docs/operations.md): install, upgrade and rollback, backup and restore,
    master-key rotation, monitoring, and incident runbooks.
  - The behaviour of running streams on kill switch and key revocation is defined and tested: they finish;
    new requests are refused.
  - Operations eval scenarios: backup/restore into a blank instance, restart without the master key,
    and a failed migration.
- **Release engineering:** a release workflow for version tags (digest-pinned base images, image pushed
  to GHCR, Trivy scan, SBOM, build-provenance and SBOM attestations, GitHub Release with sdist and
  wheel), a manual PyPI trusted-publishing workflow, a Docker smoke-test job, a gitleaks secret scan, a
  coverage floor and Dependabot. See [docs/release.md](docs/release.md).
- ADR 0011: "verified upstream by the maintainers" (catalog `live_probe` date) is distinct from
  "verified on this install"; amends ADR 0005.
