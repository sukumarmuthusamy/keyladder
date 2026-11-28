# Keyladder architecture

Status: baseline v0.1 (design freeze for the first implementation pass). Changes go through an ADR in `docs/adr/`.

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
  app.py               FastAPI factory, middleware, static mount, lifespan (migrations, reconciler)
  settings.py          env/bootstrap configuration (pydantic-settings), single source of precedence
  cli.py               `keyladder` command (serve, init, migrate, apply, export, backup, restore,
                       rotate-master-key, mock-upstream, eval, reset-owner)
  errors.py            stable error codes + OpenAI/Anthropic error envelopes
  clock.py             injectable clock (tests use a fake clock)
  db/                  SQLAlchemy models, session factory, dialect helpers, alembic migrations
  security/            crypto (envelope encryption), passwords, sessions, csrf, virtual keys, redaction
  catalog/             provider profiles + model capability registry (bundled YAML, versioned)
  providers/           adapter interface, openai_compat adapter, anthropic adapter, mock adapter, plugin loader
  protocol/            request/response models for /v1 (OpenAI chat, Anthropic messages), SSE codec, translation
  routing/             requirements, candidate builder, filters, strategies, engine, health/circuit breaker
  quota/               limit resolution, admission (reserve), settlement, lease expiry, owner resolution,
                       cost estimation: every write to the usage ledger
  services/            inference pipeline, reconciler loop (services/reconciler.py, which calls
                       quota.admission.expire_leases), config apply, credentials, backups, traces
  observability/       traces, attempts, metrics, logging config (allowlist redaction)
  api/                 routers: v1 (data plane), admin (control plane), health
  evals/               scenario fixtures, runner, report rendering
  mock_upstream/       standalone fake provider server with scripted failure injection
  static/app/          built dashboard (generated, not committed)
web/                   dashboard source (React + Vite + TypeScript)
tests/                 unit, integration, concurrency, security, contract, e2e
evals/scenarios/       versioned evaluation scenarios (YAML)
```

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
  - a concrete model (`gemini-2.5-flash`, or provider-qualified `groq/llama-3.3-70b-versatile`), which is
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
- Logs use an allowlist of fields; prompts/responses are never stored unless the owner enables content capture.
