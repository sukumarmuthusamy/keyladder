# Data-plane API (`/v1`)

Keyladder speaks the OpenAI Chat Completions and Anthropic Messages protocols. Point an SDK at
`http://127.0.0.1:8787/v1` (OpenAI) or `http://127.0.0.1:8787` (Anthropic) and use a Keyladder
**virtual key** (`kl-…`) as the API key. Field-level compatibility is described in
[compatibility.md](compatibility.md), routing in [routing.md](routing.md), and limits in
[quotas.md](quotas.md).

## Authentication

| Endpoint | Accepted credentials |
|---|---|
| `/v1/chat/completions`, `/v1/embeddings` | `Authorization: Bearer kl-…` |
| `/v1/messages`, `/v1/models` | `Authorization: Bearer kl-…` or `x-api-key: kl-…` |

* The key is checked against the database on **every** request. Revocation, expiry and disabling
  the project take effect immediately.
* Every authentication failure returns the same `401 invalid_api_key` (missing, malformed, unknown,
  revoked, expired, or project disabled), so callers cannot probe which keys exist.
* Dashboard session cookies are **never** accepted on `/v1`, and virtual keys are **never** accepted on
  `/admin` (`401 api_key_not_allowed`).
* A key belongs to one project. The effective route allow-list is the intersection of the project's and
  the key's `allowed_routes` (`null` means no restriction at that level). A key whose routes are
  restricted, without an explicit `allowed_models` list, cannot pin concrete models.
* Reserve access requires both `project.may_use_reserve` and `key.may_use_reserve`.
* A key may be scoped to endpoints with `allowed_endpoints`, a list of `chat`
  (`/v1/chat/completions`), `messages` (`/v1/messages`), `embeddings` (`/v1/embeddings`) and `models`
  (`/v1/models`); `null` (the default) means all. Any other endpoint answers
  `403 endpoint_not_allowed` right after authentication, before routing or any upstream call.
* A key may carry a per-request cost ceiling, `max_cost_micro_usd`. Paid candidates whose estimated
  maximum cost is higher are rejected with the reason `cost_ceiling_exceeded`; a route can set its own
  ceiling and the lower one applies (see [routing.md](routing.md#route-configuration-version-1)).

## Endpoints

### `POST /v1/chat/completions`

This is OpenAI Chat Completions, streaming and non-streaming, with tools and structured output.

`model` takes one of the following:

* a route (an owner route, or a preset: `auto`, `free`, `fast`, `cheap`, `reliable`, `reasoning`, `exact`);
* a concrete model as `model_id` or `provider/model_id`, which is a pin with no fallback to another
  model;
* `default`, meaning the project's default route (otherwise `auto`).

The response `model` field is the model id the upstream actually used, never the alias.

### `POST /v1/messages`

This is Anthropic Messages. The request is translated to the internal (OpenAI) shape, routed exactly
like a chat completion, and the response or stream is translated back:

* errors use the Anthropic envelope;
* `anthropic-version` is accepted, whatever its value;
* tool-use ids are preserved;
* in streams, tool blocks are emitted when the call completes (buffered tool mode).

### `POST /v1/embeddings`

This is OpenAI embeddings. It is routed only to deployments whose model has the `embeddings`
capability and whose adapter supports embeddings. Anything else is rejected with
`missing_capability:embeddings`.

### `GET /version` (unauthenticated)

`{"name": "keyladder", "version": "<semver>", "git_sha": "<commit or null>", "protocols":
["openai.chat", "anthropic.messages", "openai.embeddings"]}`. `git_sha` comes from `KEYLADDER_BUILD_SHA`
(set by the Docker build), else from `.git` when running from a checkout, else `null`.

### `GET /v1/models`

Lists the routes and concrete models this key may use, in the OpenAI list shape. Each entry has an extra
`keyladder` object:

* for a route: `type`, `strategy`, `free_only` and `description`;
* for a model: `type`, `provider`, `model_id`, `context_window`, `max_output_tokens`, `free_tier`,
  `capabilities` and `credentials`.

Concrete models are listed as `provider/model_id`.

## Request headers and overrides

Overrides can only **narrow** routing. They can never add candidates, raise limits or enable paid
usage.

| Header | Body equivalent (`keyladder` field) | Effect |
|---|---|---|
| `x-keyladder-provider: groq` | `"keyladder": {"provider": "groq"}` | only this provider |
| `x-keyladder-max-attempts: 2` | `"max_attempts": 2` | lower the route's attempt cap (1–10) |
| `x-keyladder-fallback: false` | `"fallback": false` | one attempt, no model fallback |
| `x-keyladder-free-only: true` | `"free_only": true` | free deployments only |
| `x-request-id: …` | | echoed as `x-client-request-id` and stored in the trace (the server always generates its own id) |

## Response headers

| Header | Meaning |
|---|---|
| `x-request-id` | the server request id (`req_<ULID>`); look the trace up in the dashboard |
| `x-client-request-id` | your `x-request-id`, if it was safe to echo |
| `x-keyladder-route` | the route used, or `model:<requested>` for a concrete pin |
| `x-keyladder-route-version` | the published version of the owner route that planned the request (e.g. `3`), or `builtin` for a preset; absent for a concrete pin |
| `x-keyladder-provider` | provider slug of the deployment that served the request |
| `x-keyladder-model` | upstream model id that served it |
| `x-keyladder-credential` | **name** of the credential used (never the secret) |
| `x-keyladder-attempts` | number of upstream dispatches made (admission denials do not count) |
| `x-keyladder-adjustments` | comma-separated adjustments the gateway or adapter made, e.g. `dropped:seed`, `renamed:max_tokens->max_completion_tokens`, `enforced_max_tokens:4096`, `ignored:cache_control…`, `uses_protected_reserve` |
| `retry-after` | on some retryable errors, when the gateway knows when a retry can succeed: seconds (see the table below) |

The routing headers (`x-keyladder-route`, `x-keyladder-route-version`, `x-keyladder-attempts`) are also
sent on error responses produced after routing.

## Execution semantics

* Candidates are tried in plan order until one succeeds, a non-retryable error occurs, the attempt cap
  is reached or the deadline passes.
* Every attempt is admitted against every applicable limit first. A denied candidate is skipped
  without any upstream call.
* After `auth_failed`/`permission_denied` or `quota_exhausted`, the remaining deployments of that
  credential, or of its pool for pooled quota exhaustion, are skipped.
* The gateway **never sleeps** for `Retry-After`. It cools the deployment down and moves on. If every
  candidate is rate limited, you get `429` with the smallest `Retry-After`.
* Deadlines (`deadline_ms` on the route) bound the whole request, including each upstream call.
* **Streaming** commits on the first chunk that carries output (content, tool call, refusal or finish
  reason). A failure before that falls back to the next candidate. After it there is no fallback; the
  stream ends with an error event:
  * OpenAI endpoint: a final `data: {"error": {"message", "type", "code", "request_id"}}` and no
    `[DONE]`;
  * Anthropic endpoint: `event: error`.

  The partial usage is recorded (estimated) and the trace status is `partial`.
* Successful upstream output is scrubbed of the credential's secret before it is returned: the raw
  secret and its JSON-escaped, base64 and percent-encoded forms are replaced with `[REDACTED]`. In
  streams this also covers a secret split across chunks, and only a possible secret prefix is held back
  until the next chunk.
* If the client disconnects mid-stream, the upstream connection is closed. The ledger row becomes
  `uncertain` if the provider may have billed it, and the trace status is `cancelled`.
* **Requests already running when access is cut.** The kill switch, key revocation, key expiry and
  disabling a project are checked when a request is admitted, not per chunk. A request admitted before
  the change runs to completion as admitted: a stream that has started keeps streaming to `[DONE]`, a
  request still trying candidates may finish its bounded fallbacks (attempt cap and deadline), and both
  are settled and traced normally. Every request that arrives after the change is refused (`503
  kill_switch_active` or `401 invalid_api_key`), including a second request on the same key while the
  first is still streaming. To cut off running streams immediately, stop the gateway process: clients
  are disconnected, upstream connections are closed and the ledger rows become `uncertain` (see
  [operations.md](operations.md#stop-everything-now)). Pinned by
  `tests/integration/test_inflight_streams.py`.

## Errors

Errors use the OpenAI envelope `{"error": {"message", "type", "code", "param", "request_id", "retryable"}}`
on `/v1/chat/completions`, `/v1/embeddings` and `/v1/models`. They use the Anthropic envelope
`{"type": "error", "error": {"type", "message", "retryable"}, "request_id"}` on `/v1/messages`.
OpenAI-envelope routing errors carry `error.details`, a list of per-candidate outcomes with credential
names and scrubbed upstream messages.

`error.retryable` (a Keyladder extension; SDKs ignore unknown fields) is `true` when the same request
may succeed later without changes, and is exactly the "Retryable" column below. A `retry-after` header
is sent only where the table names one; for the other retryable errors, back off on your own.

| Code | HTTP | Retryable | When |
|---|---|---|---|
| `invalid_api_key` | 401 | no | missing, malformed, unknown, revoked or expired key, or disabled project |
| `invalid_request` | 400 | no | invalid JSON or field values, or the upstream rejected the request as invalid (not retried on another candidate) |
| `unsupported_parameter` / `unsupported_feature` | 400 | no | a field or feature Keyladder does not support (see compatibility.md) |
| `request_too_large` | 413 | no | body or input limits exceeded |
| `model_not_found` | 404 | no | `model` names no route and no model |
| `model_not_served` | 404 | no | `model` names a known model (catalog or owner-added) that no enabled credential serves, e.g. `model 'groq/openai/gpt-oss-120b' is known but no enabled credential can serve it (add a groq credential)`. The message also covers a credential that is not assigned the model and a model the owner disabled. |
| `endpoint_not_allowed` | 403 | no | the key's `allowed_endpoints` does not include this endpoint |
| `route_disabled` | 404 | no | the owner disabled this route |
| `route_not_allowed_for_key` | 403 | no | the key or project may not use this route |
| `no_eligible_candidates` | 400 | no | every deployment was rejected by a permanent reason: capability, context, paid/free rules, cost ceiling, key scope. The message summarises the reason codes. |
| `no_eligible_candidates` | 503 | yes (`Retry-After`) | every rejected deployment is only cooling down or circuit-open |
| `quota_exhausted` | 429 | yes (`Retry-After` = earliest reset) | every candidate was denied by a Keyladder limit; no upstream call was made |
| `rate_limited` | 429 | yes (`Retry-After` = smallest upstream hint) | every attempted candidate was rate limited or out of quota upstream |
| `context_too_long` | 400 | no | the upstream reported the prompt too long |
| `content_filtered` | 400 | no | the upstream's moderation refused the request |
| `translation_failed` | 502 | no | the upstream response could not be translated to the Anthropic shape |
| `all_candidates_failed` | 502 / 503 | yes | every attempted candidate failed with a retryable upstream error, or none could be dispatched |
| `upstream_timeout` | 504 | yes (but see note) | read timeout after dispatch. It is not retried elsewhere unless the route sets `retry_uncertain`, because the provider may already have processed and billed it. |
| `deadline_exceeded` | 504 | yes | the route deadline expired before a candidate could finish |
| `kill_switch_active` | 503 | no | the owner engaged the kill switch. It lasts until the owner lifts it, so no `retry-after` is sent and automatic retries do not help. |
| `admission_unavailable` | 503 | yes (`Retry-After: 1`) | the ledger database is unavailable; nothing was dispatched (fail closed) |
| `master_key_rotated` | 503 | no | `rotate-master-key` ran while this server was up; restart Keyladder to load the new key. Credential writes in the admin API are refused with the same code. |
| `service_unavailable` | 503 | yes (`Retry-After: 1` when the database is unavailable) | the server is starting or the database is unavailable |

Mid-stream error events use the codes `stream_interrupted`, `translation_failed` or the upstream error
class.

## Admin endpoints added by the data plane

These live under `/admin/api` and require the owner session plus CSRF, like the rest of the control
plane.

| Endpoint | Purpose |
|---|---|
| `POST /simulate` | Dry-run routing. Body: `{key_id | project_id, model, body?, requirements?, overrides?, route_config?}`. `route_config` dry-runs an unpublished route configuration (for example a draft) as the route named by `model`, which may be an existing route, a preset or a new name (not `default`); it is validated like a publish, never stored, and the result carries `route_config_override: true`. `requirements` and `overrides` are typed and bounded; bad input gives 400. It applies the same principal checks as `/v1`: a revoked or expired key, a disabled project, or the kill switch gives `error.code` `invalid_api_key` (with `reason`), `project_disabled` or `kill_switch_active`, and no candidates. Project mode never assumes the protected reserve. It runs the same snapshot, permission checks and `plan()`, plus a read-only admission check per candidate. It returns the plan, the explanation, per-candidate admission, and `would_try`. It makes no upstream call and no ledger write. |
| `PUT /routes/{id}/draft` | Save the route's draft `{config, comment?}`. It never affects traffic and does not bump the configuration version. Only structural checks apply (JSON object, size, depth); the response's `draft.validation` says whether it would validate, and `draft.stale` whether the published version changed since the draft was started. `DELETE` discards it. See [ADR 0010](adr/0010-route-drafts-and-publishing.md). |
| `POST /routes/{id}/draft/check` | Run the publish validation and synthetic checks on the saved draft without publishing. Body `{project_id?, waive?}`. |
| `POST /routes/{id}/publish` | Publish the draft. Body `{comment, project_id?, waive?}`; `comment` is required. Passes only if the draft validates (else `400`) and every synthetic check (`chat`, `tools`, `strict_json`, `stream`) finds an eligible candidate, except those listed in `waive` (at least one must stay required; waivers are recorded in the audit entry); otherwise `422 publish_checks_failed` with every check in `error.details`, each with a message saying why. Cooldowns, open circuits, exhausted limits and the kill switch are ignored, and so are project-scoped credential restrictions unless `project_id` is given. `409` when there is no draft or it equals the published config. On success the draft becomes a new current version and the configuration version is bumped. `POST /routes` and `PATCH /routes/{id}` with `config` still publish directly, like `keyladder apply`. |
| `GET /ledger/uncertain` | List uncertain ledger rows. |
| `POST /ledger/{id}/resolve` | Settle an uncertain or settled row with owner-entered, bounded amounts, or release it. The update is conditional (409 if the row changed meanwhile) and audited. |
| `POST /ledger/reconcile` | Run one reconciler pass now. |
| `POST /credentials/{id}/discover-models` | Owner-triggered model listing with that credential. Unknown models are added as `origin=discovered` with unknown capabilities (except `chat: inferred`) and unknown price, so they are never routed until the owner completes them. Bounds: at most 2,000 new models per call and 5,000 discovered models per provider; ids must match `[A-Za-z0-9._:/@+-]{1,256}`; the context window is clamped to 10,000,000. The response adds `skipped` (the first 50 entries, each with a reason), `skipped_count` and `truncated`. |
| `POST /credentials/{id}/test` | Real check through the adapter: a model listing or key-info endpoint, never an inference call. On `auth_failed`/`permission_denied` the credential is quarantined; on success the quarantine is cleared. |
| `DELETE /demo` | Remove demo data. |
| `GET /usage/latency?since=&until=` | Latency percentiles (nearest rank) from the traces in the window (default: the last 24 h): `overall`, `providers` (busiest first), `models` and `deployments` (credential x model, from the attempts). Each has request (or attempt) and error counts and p50/p95 of total latency (successful requests), `upstream_*` (time in upstream calls) and `overhead_*` (gateway time). At most the latest 50,000 requests are read (`truncated`). |
| `GET /traces/export?since=&until=&status=&project_id=&limit=` | JSON Lines (`application/x-ndjson`, attachment), newest first: each trace's metadata, decision and attempts. Never captured content, prompts, responses or secrets. Audited as `trace.export`. |
| `GET /audit/export?since=&until=&action=&limit=` | JSON Lines of audit events, newest first. Audited as `audit.export`. |
| `POST /content/purge` | Delete all captured content now (`{purged}`); trace metadata stays. Audited as `content.purge`. |
| `POST /models/{id}/probe` | Capability probes, the engine of `keyladder live-check --probe`. Body `{consent, dry_run, credential_id?, include_vision, reprobe, allow_paid}`. `dry_run: true` returns the plan (and the no-inference credential check) without any probe; running needs `consent: true` (else 400, `param: consent`). Same caps, per-provider delay and paid rule as the CLI: a paid target is skipped as `refused: …` unless `allow_paid`, `paid_usage_enabled` and the credential's `paid_allowed` are all set. Results (`verified`/`unsupported`) are recorded on the model with `source=live_probe`. One run at a time (409). Audited as `model.probe`. The credential defaults to the first enabled one of the provider that serves the model. |
| `GET /health/deployments?provider=&credential=` | One row per deployment (credential x model): `state` ∈ `healthy`, `cooling_down`, `circuit_open`, `half_open`, `quarantined`, `disabled`, with a stable `reason` (for example `deployment_cooldown`, `credential_cooldown`, `pool_cooldown`, `credential_quarantined`, `credential_disabled`, `provider_disabled`, `provider_not_configured`, `model_not_found`, `awaiting_probe`, `probe_in_flight`). Also returns `cooldown_until`, `opened_until`, `consecutive_failures`, `trip_count`, counters, latency EWMA, `last_error_class` (class only, never upstream text), `last_success_at`/`last_failure_at`, `probe_started_at` and `provider_ratelimit` (the provider-reported snapshot, or null). The response also has `providers` (enabled, counts, provider-wide cooldown; none are set today) and `pools` (`cooldown_until`, `cooling_down`). `credential` accepts an id or a name. |
| `POST /playground` | Runs a chat completion through the exact `/v1/chat/completions` pipeline as a **project** (no virtual key). Body: `{project_id, model, messages, max_tokens?, temperature?, tools?, tool_choice?, response_format?, stream?, overrides?: {provider, max_attempts, fallback, free_only}}`. It is subject to the same permission merge, paid rules, admission and limits; playground traffic counts against the project's limits and never uses the protected reserve, which requires a key flag. The trace has `endpoint=/admin/api/playground` and `decision.source=playground`, and an audit event `playground.request` records metadata only (model, stream, message and tool counts, trace id). It returns `{trace_id, response: <chat.completion>, served_by: {route, provider, model, credential, attempts}}`, or SSE when `stream: true` (header `x-keyladder-trace-id`). Errors use the OpenAI envelope with the same codes as `/v1`. Unknown project: 404; disabled project: 400. |

## Content-Security-Policy

Every response carries `style-src 'self'` (no `'unsafe-inline'`). The dashboard's HTML document gets a
fresh per-response nonce in `style-src 'self' 'nonce-…'` and in `<meta name="csp-nonce">`, with
`cache-control: no-store`. The reason: Radix menus, popovers and selects lock page scroll by injecting
one `<style>` element at runtime (`react-remove-scroll-bar`), and the SPA hands the nonce to that
injector. No other inline style is allowed.

## Demo mode

`keyladder serve --demo` (or `KEYLADDER_DEMO=1` in the environment or `.env`) runs the bundled mock provider in process, at
`/_demo/mock` for loopback clients only. It seeds a configuration clearly labelled DEMO:

* two mock providers;
* three fake credentials with a priority ladder and a shared pool;
* mock models;
* the `demo` project and route;
* limits, including a protected reserve.

Create a key for the `demo` project and call `model: "demo"`. Remove the demo data with
`keyladder demo --remove` or `DELETE /admin/api/demo`; usage history is kept.
