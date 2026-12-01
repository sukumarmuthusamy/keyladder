# Keyladder architecture

Status: baseline v0.1, kept in sync with the code (package layout, CLI and observability last checked on 2026-11-30). Design changes go through an ADR in `docs/adr/`.

## 1. Shape of the system

Keyladder is a single Python process (a "modular monolith") that serves three surfaces on one port
(default `127.0.0.1:8787`):

| Surface | Path prefix | Auth | Purpose |
|---|---|---|---|
| Data plane | `/v1/*` | `Authorization: Bearer kl-…` virtual key (or `x-api-key` for the Anthropic-style endpoint) | inference: chat completions, messages, embeddings, models |
| Control plane | `/admin/api/*` | owner session cookie + CSRF header + Origin check | providers, credentials, pools, models, routes, projects, keys, limits, traces, audit, settings |
| Dashboard | `/` (static SPA) | same session as control plane | React app built into the Python wheel |
| Health | `/health/live`, `/health/ready`, `/version` | none (no secrets, no internals) | orchestration |

A virtual key can never call a control-plane route, and a session cookie is never accepted on the data plane.

```
client (OpenAI SDK, LangChain, agent, CLI)
   │  Bearer kl-…
   ▼
[auth: virtual key → project]─►[validate + normalize request]─►[derive requirements]
                                                                     │
                                       ┌─────────────────────────────┘
                                       ▼
                     [candidate builder: route → (credential, model) pairs]
                                       │  annotate every rejection
                                       ▼
                     [filters: enabled, scope, capability, context, paid/free, health/cooldown]
                                       │
                                       ▼
                     [ranker: strategy (priority | round_robin | weighted | latency | cost | reliability)]
                                       │
                 ┌──── for each ranked candidate, within attempt cap + deadline ────┐
                 ▼                                                                   │
     [admission: atomic reserve across every applicable limit]──denied──► next ─────┤
                 │ admitted                                                          │
                 ▼                                                                   │
     [adapter: provider profile → HTTP upstream]──retryable failure──► cooldown ────┘
                 │ success / committed stream
                 ▼
     [settle usage + cost] ──► [trace + attempts persisted] ──► response
```

## 2. Package layout

```
src/keyladder/
  app.py               FastAPI factory, middleware, static mount, lifespan (migrations, master key, reconciler)
  runtime.py           opens the database, migrates, loads and verifies the master key (CLI and server)
  settings.py          env/bootstrap configuration (pydantic-settings), single source of precedence
  build_info.py        build commit and served protocols for GET /version
  cli.py               the `keyladder` command (see below)
  errors.py            stable error codes + OpenAI/Anthropic error envelopes
  clock.py, ids.py     injectable clock (tests use a fake clock); ULID ids
  db/                  SQLAlchemy models, engine/session factory, dialect types, transactions,
                       routing-config version (config_version.py), Alembic migrations (migrate.py)
  security/            envelope encryption and the master key, passwords (Argon2id), sessions, CSRF,
                       virtual keys, login throttling, redaction, local-peer rules, file permissions,
                       server lock
  catalog/             bundled provider profiles and model seed (providers.yaml, models.yaml), the loader
                       (registry.py), capability vocabulary, pricing, egress (base-URL) rules
  providers/           adapter interface (base.py), openai_compat and anthropic adapters, the guarded HTTP
                       client (http.py), adapter registry with the opt-in plugin loader (registry.py; the
                       `mock` adapter type is openai_compat pointed at the bundled mock upstream)
  protocol/            /v1 request/response models (OpenAI chat, Anthropic messages), SSE codec, token
                       estimates, protocol errors
  routing/             requirements, route config and presets, snapshot types, engine (candidates, filters,
                       strategies, plan), health and circuit breaker
  quota/               limit windows, usage reads, admission (reserve, settle, release, mark uncertain,
                       leases, owner resolve): every write to the usage ledger
  services/            inference pipeline (inference*.py), snapshots, reconciler, config apply/export,
                       credentials, providers, models, limits, routes and publishing, owner, audit, traces,
                       backups, master-key rotation, catalog sync, live checks, demo data, simulator
  observability/       logging configuration: one stderr handler, key=value format, allowlist redaction
  api/                 routers: v1 (data plane), admin/* (control plane), health; middleware, dependencies
  evals/               evaluation lab: scenario schema and loader, isolated gateways, scripted upstream,
                       runner, operations steps, checks, metrics, reports, admin API
  mock_upstream/       standalone fake provider server with scripted failure injection
  static/app/          built dashboard (generated by `npm run build`, not committed)
web/                   dashboard source (React + Vite + TypeScript)
tests/                 unit, integration, concurrency, security, contract, packaging (Playwright e2e: web/e2e)
evals/scenarios/       versioned evaluation scenarios (YAML), one directory per category
benchmarks/            the comparison benchmark (`keyladder bench`; not part of the wheel)
```

The CLI (`keyladder --help`):

| Command | Purpose |
|---|---|
| `serve [--demo]` | run the gateway (migrates on start unless `KEYLADDER_AUTO_MIGRATE=false`) |
| `migrate` | upgrade the schema to the newest revision (forward only) |
| `reset-owner` | print a one-time link that creates or resets the owner (local access) |
| `apply FILE`, `export` | apply / export the non-secret YAML configuration |
| `backup [--keep N]`, `restore FILE [--force]` | encrypted backups and atomic restore |
| `rotate-master-key` | re-wrap every credential under a new master key |
| `demo --remove` | remove demo data |
| `live-check [--probe]` | check real credentials; with `--probe`, verify capabilities with tiny calls |
| `eval list / validate / run` | the evaluation lab |
| `bench` | the comparison benchmark (source checkout only) |
| `mock-upstream` | the scripted fake provider |
| `version` | print the version |

Boundary rules (enforced by an import-linter style test):
- `providers/*` must not import `api/*`, `db/*`, or `quota/*`. Adapters receive a decrypted secret and a
  normalized request; they cannot choose another provider or touch budgets.
- `routing/*` is pure logic over snapshots (no DB access); the engine receives a snapshot and returns
  an ordered plan with reasons. This makes the routing simulator exact: the dry-run calls the same code.
- `quota/*` owns every write to the usage ledger: reserve, settle, release, mark uncertain, adjustments,
  lease renewal and expiry (the reconciler in `services/` calls `expire_leases`), and the owner's resolve
  (the admin API calls `resolve`). `tests/test_final_review_fixes.py::test_only_quota_writes_the_usage_ledger`
  enforces it with an AST check.

## 3. Domain model

- **Provider profile** (catalog, code-defined): slug, adapter type, base URL, auth scheme, quirks
  (parameter renames/unsupported fields, usage-in-stream support, rate-limit header parsing), docs link.
  Custom OpenAI-compatible endpoints are profiles created by the owner with an explicit trusted base URL.
- **Credential**: a named secret for one provider (many per provider). Has priority (integer, lower =
  tried first), enabled flag, optional pool, allowed models, allowed projects, paid opt-in, concurrency cap,
  cooldown state, health, last validated/used, expiry/rotation note. Secret is envelope-encrypted.
- **Quota pool**: groups credentials that draw on the same provider-side account so limits are not
  multiplied by adding keys.
- **Model**: a provider model with capability states, limits, pricing (versioned, dated, sourced),
  free-tier flag, lifecycle. Capability state ∈ {verified, documented, inferred, unknown, unsupported}.
- **Deployment** (derived, not stored): a (credential, model) pair. This is the unit of routing,
  health and admission.
- **Route**: what a client names in `model`. Either:
  - an alias (e.g. `auto`, `fast`, `coder`) with a strategy and an ordered list of targets, or
  - a concrete model (`gemini-2.5-flash`, or provider-qualified `groq/openai/gpt-oss-120b`), which is
    a pin: only deployments of that model are candidates, no fallback to another model unless the
    request or route allows it.
- **Project** and **virtual key**: keys belong to one project; project carries route permissions,
  default route, budget and limits. Keys may further narrow models/routes and carry their own limits.
- **Limit**: `{scope, metric, window, cap, reserve}`; scope ∈ gateway | project | key | provider |
  credential | pool | model; metric ∈ requests | input_tokens | output_tokens | total_tokens |
  cost_micro_usd | concurrent; window ∈ minute | hour | day | month | rolling(N seconds) | none,
  with timezone and reset offset for calendar windows (providers do not all reset at UTC midnight).

## 4. Routing precedence (deterministic)

1. **Hard security constraints** — key scope, project permissions, credential allowed-projects, kill switch,
   paid-usage master switch. Nothing below can widen these.
2. **Route resolution** — `model` names an alias or a concrete model. Unknown → `model_not_found`.
3. **Candidate expansion** — alias targets in their listed order; a target is a model selector and
   expands to that model's deployments ordered by credential priority. The default `auto` route lists
   every enabled deployment ordered by `(credential.priority, model rank within credential, credential.id)`.
4. **Filters** (each rejection recorded with a reason code): credential disabled/expired, model disabled or
   retired, capability mismatch, context window too small, max output too small, paid not allowed,
   price unknown with paid traffic, cooldown/circuit open, limit already exhausted (pre-check).
5. **Ranking** by the route's strategy. `priority` keeps step-3 order. Other strategies reorder survivors
   and fall back to step-3 order for ties, so results are always deterministic for a given snapshot
   (weighted/round-robin use a persisted counter or a seed derived from the request id).
6. **Execution** — try candidates in order until success, a non-retryable error, the attempt cap, or the
   deadline. Each attempt is admitted atomically before dispatch.
7. Request-level overrides (`keyladder` extension fields or `x-keyladder-*` headers) may only *narrow*:
   pin a provider, lower attempts, forbid fallback, require free-only. They cannot add credentials,
   raise limits, or enable paid usage.

## 5. Admission and accounting

- One ledger table, `usage_entries`, with one row per upstream attempt (and rows for manual adjustments).
  Each row carries every scope dimension (project, key, provider, credential, pool, model) and amounts:
  reserved_* (estimates, upper bounds) and settled_* (observed), plus `state` ∈ reserved | settled |
  released | uncertain.
- Effective usage of a limit in its window = Σ settled for settled rows + Σ reserved for reserved/uncertain rows.
- Admission transaction: resolve all applicable limits for the deployment → lock their `limits` rows in
  ascending id order (PostgreSQL `SELECT … FOR UPDATE`; SQLite takes the database write lock with
  `BEGIN IMMEDIATE`) → compute usage → check `usage + request ≤ cap − reserve` (or `≤ cap` when the caller is
  allowed to draw on reserve) for every limit → insert the reservation row → commit. All or nothing.
- Settlement replaces reservation amounts with observed usage. Missing usage → keep the estimate and
  mark `usage_confidence = estimated`.
- Leases: each reservation has `lease_expires_at`. The reconciler releases undispatched expired rows and
  marks dispatched-but-unfinished rows `uncertain` (still counted). The owner can resolve uncertain rows.
- Money is integer micro-USD. Paid usage is off by default (gateway setting and per-credential opt-in
  both required). Unknown price on a paid path is a denial.
- Database unavailable → fail closed (`503 admission_unavailable`).

## 6. Failure handling

Each adapter maps upstream outcomes to an `ErrorClass`: `rate_limited`, `quota_exhausted`, `auth_failed`,
`permission_denied`, `model_not_found`, `invalid_request`, `context_too_long`, `content_filtered`,
`upstream_unavailable` (5xx), `connect_error`, `connect_timeout`, `read_timeout`, `malformed_response`,
`stream_interrupted`, `cancelled`. Policy table:

| Class | Fallback to next candidate | Cooldown scope | Ledger outcome |
|---|---|---|---|
| rate_limited | yes | deployment (honours Retry-After, capped) | settled (request counted) |
| quota_exhausted | yes | credential/pool until provider reset | settled |
| auth_failed / permission_denied | yes (different credential) | credential quarantined | settled |
| model_not_found | yes | deployment disabled until re-validated | settled |
| upstream_unavailable, connect_error | yes | circuit breaker on deployment | released if never sent, else settled |
| connect_timeout | yes | circuit breaker | released (not received upstream) |
| read_timeout | only if route allows `retry_uncertain` | circuit breaker | uncertain |
| invalid_request, context_too_long, content_filtered | no (same request would fail elsewhere or change semantics) | none | settled |
| malformed_response | yes, non-streaming only | circuit breaker | settled |
| stream_interrupted after first byte | never (client already saw output) | circuit breaker | settled with partial usage |

Retries of the *same* deployment are off by default; fallback moves to the next candidate.
Streaming commits on the first byte forwarded to the client.

## 7. Security model (summary; see `docs/security/threat-model.md`)

- Provider secrets: AES-256-GCM, random 256-bit data key per secret, data key wrapped by the master key
  (key id recorded), AAD binds credential id + provider slug + secret version.
- Master key: `KEYLADDER_MASTER_KEY` env or `data/master.key` generated on first run (0600). Rotation
  re-wraps data keys in one transaction after a verified decrypt test.
- Virtual keys: `kl-<public id>-<43-char random>`; stored as SHA-256 digest; one-time reveal; prefix shown.
- Owner: single owner, Argon2id, first-run setup token printed to the server console, opaque session token
  (hashed in DB) in an HttpOnly SameSite=Strict cookie, CSRF token header on mutations, Origin check,
  login throttling, idle and absolute expiry.
- No arbitrary upstream URLs from requests. Custom endpoints are owner-configured; private/loopback
  addresses are refused unless the endpoint is explicitly marked local (e.g. Ollama).
- Logs use an allowlist of fields. Traces hold routing metadata, never prompts or responses; storing
  content is a separate, opt-in setting (`content_capture`, see `docs/configuration.md`).

## 8. Observability (what exists)

- **Request traces** (`requests`) and **attempts** (`request_attempts`): one trace per data-plane request
  with the routing decision (plan, every rejection reason, admission results), status, error code,
  tokens and cost; one attempt row per upstream call with its outcome or error class. Written by
  `services/traces.py`, kept `trace_retention_days` (default 14), read through `/admin/api/traces` and
  exported as JSON Lines (`/admin/api/traces/export`, metadata only). Never prompts, responses or secrets.
- **Timings** on every trace: `total_ms` (request start to outcome), `first_byte_ms` (streams),
  `upstream_ms` (sum of the dispatched attempts' upstream time) and `overhead_ms` (`total_ms - upstream_ms`:
  the gateway's own time). Every attempt has `latency_ms` (its upstream time) and `overhead_ms` (gateway
  time before dispatch: admission, egress check, secret decrypt, request build).
- **Latency metrics**: `GET /admin/api/usage/latency` computes nearest-rank p50/p95 of total latency,
  upstream time and overhead over a window (default the last 24 h) from the traces, overall and per
  provider (busiest first), per model and per deployment (credential x model, from the attempts). The
  dashboard shows the headline numbers and top providers on Overview and the per-deployment table on
  Health. There is no Prometheus/OpenTelemetry exporter; these are computed on request from the database.
- **Captured content** (`trace_contents`, opt-in `content_capture`, off by default): scrubbed request
  messages and response text per trace with a short retention of its own (24 h by default), purged by the
  reconciler and by `POST /admin/api/content/purge`. See `docs/configuration.md#content-capture`.
- **Usage ledger** (`usage_entries`): the source of truth for usage and spend, read through
  `/admin/api/usage/*` and `/admin/api/ledger/uncertain`.
- **Deployment health** (`deployment_health`): cooldowns, circuit state and a latency EWMA per credential
  and model (used by the `latency` routing strategy), read through `/admin/api/health/deployments`.
  Capability probes (`POST /admin/api/models/{id}/probe`, the engine of `keyladder live-check --probe`)
  record verified/unsupported capability states on the model.
- **Audit events** (`audit_events`): every management change with actor and request id, kept
  `audit_retention_days` (default 90), read and exported through `/admin/api/audit*`.
- **Logs**: `observability/logging.py` configures one stderr handler, `<time> <LEVEL> <logger>: <message>
  key=value …`, with only allowlisted structured fields (`security/redaction.py`) and an `event=` name on
  the operationally relevant lines.
- **Health endpoints**: `/health/live`, `/health/ready` (database reachable) and `/version` (semantic
  version, the build's git commit when known, and the served protocols).

What to watch, and the alerts worth having, are in [`operations.md`](operations.md#monitoring).

## 9. Design documents

The blueprint asked for a set of design artifacts. They are merged into the documents that are kept
current with the code, rather than kept as separate files:

| Blueprint artifact | Where it lives |
|---|---|
| PRD (goals, users, journeys) | `README.md` (what and why, quick start) and §1 of this document |
| Architecture | this document; decisions in `docs/adr/` |
| ERD / data model | [`data-model.md`](data-model.md) (tables, keys, lifecycle, migrations, backups) |
| API contract | [`api.md`](api.md) and the generated [`openapi.json`](../openapi.json) |
| Routing schema | [`routing.md`](routing.md) (route config fields, presets, strategies, reason codes) |
| Budget accounting | [`quotas.md`](quotas.md) and ADR 0004 |
| Provider matrix | [`providers.md`](providers.md), [`compatibility.md`](compatibility.md), [`live-validation-results.md`](live-validation-results.md) |
| Threat model, OWASP API Top 10 mapping | [`security/threat-model.md`](security/threat-model.md) |
| Evaluation plan, release gates | [`evaluation.md`](evaluation.md) (metrics and gates), [`benchmarks.md`](benchmarks.md) |
| OPERATIONS (runbooks) | [`operations.md`](operations.md) |
| Release process, RELEASE_GATES for shipping | [`release.md`](release.md) |
| Known limitations | `security/threat-model.md` ("Residual risks"), `quotas.md` ("What the gateway cannot see"), the limitations sections of `evaluation.md` and `benchmarks.md` |
| OPEN_QUESTIONS | none kept as a file: a question that gets decided becomes an ADR; known gaps are in the limitations above |
