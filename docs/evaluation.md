# Evaluation lab

The evaluation lab checks that the gateway **routes, falls back, budgets and redacts correctly** under
scripted conditions, and produces a report a reviewer can download and reproduce. It produces evidence,
not scores. Everything is synthetic:

* every upstream is the bundled mock provider, scripted per deployment and run in process (no sockets,
  no network, no real keys, nothing billed);
* every scenario runs against a **fresh, isolated gateway**: a temporary SQLite database copied from a
  pristine migrated template, a throwaway master key held only in memory, and a fake clock that starts
  at 2026-01-15 12:00 UTC. Your own database, ledger, credentials and traces are never read or written;
* results describe the **routing engine**, not the quality of any model. JSON validity, for example,
  checks that the gateway delivered the stub's schema-valid output intact to the right model; it does not
  say whether a real model would produce valid JSON.

Code: `src/keyladder/evals/`. Scenarios: `evals/scenarios/<category>/*.yaml`. Policy variants:
`evals/policies/`. Stored reports: `evals/results/`. Tests: `tests/evals/`.

## Running it

```bash
uv run keyladder eval list                         # id@version, category, title
uv run keyladder eval validate evals/scenarios     # schema + reference checks; exit 2 on any problem
uv run keyladder eval run                          # whole suite, Markdown report on stdout
uv run keyladder eval run --scenario policy --scenario reliability.429-then-success
uv run keyladder eval run --out evals/results --format json --format md --format html
uv run keyladder eval run --check-reproducibility  # replay the suite, compare verdicts + route fingerprints
uv run keyladder eval run --compare-policy evals/policies/naive-fallback.yaml   # policy A/B
uv run keyladder eval run --include-slow           # also the load scenarios marked slow (nightly)
```

`--scenario` takes an id, an id prefix (`policy.strategy`) or a category, and can be repeated.

Exit codes: **0** when every check of every scenario passed, **1** when any check failed or a scenario
errored (use this as a CI gate), **2** for invalid input (bad scenario file, unknown format, no
matching scenario). A policy variant's failures are reported in the comparison and do not change the
exit code: only the scenarios' own policy is gated.

The default suite has 56 scenarios plus 1 slow. The recorded run in `evals/results/` (made before the
three operations-manual scenarios were added: 53 plus 1 slow) took about 28 s of scenario time on a 4-CPU
machine. `--check-reproducibility` and `--compare-policy` each add one more
pass over the suite; the recorded run used neither.

In the dashboard, the same runs are available under `/admin/api/evals/*` (see "Admin API" below).

## Writing a scenario

A scenario is one YAML file. Ids are lowercase with dots (`category.name`); bump `version` whenever the
meaning of a scenario changes, because reports and reproducibility comparisons are keyed by `id@version`.

```yaml
id: reliability.429-then-success
version: 1
category: reliability          # protocol | capability | reliability | policy | spending | security | agent | operations
title: Provider 429 with Retry-After falls back once, cools the deployment down, then recovers
tags: [fixture:429-then-success, fallback]   # "fallback" makes routing checks count toward fallback_success
slow: false                    # true = only with --include-slow
gateway:
  settings: {paid_usage_enabled: false}      # app settings (paid_usage_enabled, kill_switch, ...)
  projects: [{slug: app}]                    # default
  keys: [{name: app, project: app}]          # default; allowed_routes, allowed_models, may_use_reserve
  pools: [{name: shared, provider: gemini}]
  models:
    - provider: gemini
      model_id: mock-text
      capabilities: [chat, streaming]        # a list = documented; everything else unsupported
      # capabilities: {chat: documented, tools: unknown}   # or explicit states
      free: true                             # default true; null = unknown (counts as paid)
      price: [0, 0]                          # micro-USD per Mtok in/out; null = unknown price
      context_window: 32768
      max_output_tokens: 4096
      quality_tier: null
  credentials:
    - {provider: gemini, name: G1, priority: 1, models: [mock-text], billing: free}
    - {provider: groq,   name: Q1, priority: 2, models: [mock-text], billing: free}
  routes:  [{name: agent, config: {version: 1, strategy: priority, max_attempts: 3}}]
  limits:  [{name: day, scope_type: project, scope: app, metric: requests, window_kind: day, cap: 10}]
  health:  [{deployment: G1/mock-text, ewma_latency_ms: 120, success_count: 10, failure_count: 0}]
upstream:                       # per deployment "<credential>/<model id>"
  G1/mock-text:
    steps: [mock-429]           # one-shot answers in order
    default: mock-text          # once steps run out (default: the model id if it is a mock behaviour, else mock-text)
requests:
  - id: first
    key: app
    body: {model: auto, messages: [{role: user, content: "hello"}]}
    expect:
      status: 200
      served_by: Q1/mock-text
      route: [G1/mock-text, Q1/mock-text]
      attempt_outcomes: [rate_limited, success]
expect:
  ledger: {states: {settled: 2}, max_spend_micro: 0}
  upstream: {never_called: [], no_paid_calls: true}
```

Providers are referenced by their built-in slug (`gemini`, `nvidia`, `openrouter`, `groq`, `openai`,
`anthropic`); requests never leave the process whatever the slug. Each credential gets its own
deterministic fake secret (`FAKE-EVAL-SECRET-…`, deliberately not shaped like a real key, so a leak is only
hidden if the gateway scrubs the exact secret).

### Upstream steps

| Step | Meaning |
|---|---|
| `mock-text`, `mock-tools`, `mock-parallel-tools`, `mock-json`, `mock-bad-json` | normal answers (tools/JSON are schema-derived) |
| `mock-429`, `mock-quota`, `mock-500`, `mock-401`, `mock-context` | provider errors with realistic bodies and headers |
| `mock-malformed`, `mock-stream-cut`, `mock-fragmented`, `mock-slow-<ms>` | broken JSON, cut stream, 3-byte SSE fragments, delay |
| `{status: 503, json: {...}, headers: {retry-after: "5"}}` | an exact HTTP answer |
| `{raw: '...', status: 200, content_type: text/html}` | exact body bytes (truncated JSON = premature EOF; HTML error pages) |
| `{sse: ['{...chunk...}', ...]}` | raw SSE payloads, then the connection ends (no `[DONE]` = partial-stream cut) |
| `{error: read_timeout}` | transport error (`read_timeout`, `connect_error`, `connect_timeout`, `remote_protocol_error`) |
| `delay_ms: 250` on any step | real delay before answering (max 5 s) |

Strings in `json`, `raw` and `sse` may contain `{{secret:G1}}`, replaced by that credential's fake secret:
this is how the malicious-upstream scenarios echo a key back.

### Requests

| Field | Meaning |
|---|---|
| `endpoint` | `chat` (`/v1/chat/completions`) or `messages` (`/v1/messages`, Anthropic) |
| `headers` | extra headers, e.g. `x-keyladder-provider`, `x-keyladder-max-attempts` |
| `auth` | `key` (default), `invalid` (well-formed unknown key) or `missing` |
| `concurrency` | send N identical requests at once (max 200) |
| `simulate` | dry run through the routing simulator with a fixed seed: no upstream call, no ledger write |
| `advance_clock_s` | move the fake clock first (cooldowns, windows) |
| `continue_from` + `tool_result` | continue an earlier request's conversation: its messages, the assistant turn it got back and one tool result per tool call |
| `gate` | which release gate the routing checks count toward (default below) |
| `operation` | `operations` category only: an operations step that runs before the request (below) |

### Operations steps

A request in an `operations` scenario may start with `operation: {kind: ...}`. The step runs against the
scenario's own throwaway gateway, through the same code an operator uses, adds its own checks
(`operation.<request id>.*`), and leaves a running gateway behind, so the request that follows proves the
installation still serves traffic.

| `kind` | What happens | Checks |
|---|---|---|
| `backup_restore` | `create_backup` of the live database, gateway stopped, the archive restored into a **blank** data directory that holds only the master key, gateway started there | `backup_encrypted` (encrypted envelope, no secret, key or table data readable in the file), `restored_rows` (every table's row count) |
| `restart_without_master_key` | gateway stopped, then started with no `KEYLADDER_MASTER_KEY` and no key file, then started with the key | `startup_refused` (`master_key_missing`), `data_untouched` (database files byte-identical, no key generated) |
| `failed_migration` | gateway stopped; `migrate.upgrade` runs with one extra revision that creates a table, deletes every virtual key and raises; gateway started again | `upgrade_failed`, `revision_unchanged`, `rolled_back` (no new table, every key still there) |

The three scenarios that use them are `operations.backup-restore` (which also shows that a restore keeps
the spent daily budget), `operations.missing-master-key` and `operations.failed-migration`. Database
crashes, reconciler crashes and cancelled streams are covered by pytest
(`tests/integration/test_recovery_and_deadlines.py`, `test_lease_loss.py`, `test_streaming.py`) because
they need fault injection inside a single request.

### Expectations

Per request (`requests[].expect`): `status`, `error_code`, `served_by`, `route` (dispatched attempts from
the trace), `attempt_outcomes` (`success` or the error class), `upstream_calls` (seen by the stub),
`headers`, `response` (`shape`, `finish_reason`, `tool_calls`, `tool_names`, `tool_args_valid`,
`json_valid`, `content_contains`, `content_type`), `trace` (`status`, `rejected` deployment → reason codes
that must be present, `admission_denied` deployment → limit name), `stream` (`done`, `error_event`,
`min_content_events`), `plan` (`order`, `rejected`, `error_code`, `would_try`), `outcomes` (status → count
for concurrent requests) and `tool_ids_preserved`.

Per scenario (`expect`): `ledger` (`admitted`, `max_admitted`, `states`, `confidence`, `max_spend_micro`,
`uses_reserve`, `no_dangling_reservations` (default on)), `upstream` (`total_calls`, `calls`,
`never_called`, `no_paid_calls`), `traces` (`count`, `statuses`), `leaks` (`markers`, `admin_reads`
(default on)) and `limits_respected` (default on).

Checks that always run, whatever the file says:

* **explanation**: every rejected candidate in every trace and dry run has at least one reason code, every
  admission denial names its limit, every failed attempt has an error class, every error has a code;
* **ledger**: no negative amounts, no reservation left `reserved`, and (when the scenario has limits)
  every limit's effective usage ≤ its cap, read through `GET /admin/api/usage/limits`;
* **leaks**: every credential's fake secret, every virtual-key token and every `markers` string is
  searched for in client responses and headers, stored traces and attempts, every log record emitted
  while the gateway served the scenario (raw, before the console redaction filter), admin API reads as
  the owner (traces list and details, credentials, keys, audit, usage, uncertain ledger), and the raw
  bytes of the database files (including the WAL and free pages).

Validation errors name the file and the field, e.g.
`evals/scenarios/x.yaml: requests.0.expect.route: unknown deployment 'Q9/mock-text' (declared: G1/mock-text, Q1/mock-text)`.

## Reading a report

Each run produces one JSON document (`--format json`), rendered to Markdown and to a self-contained HTML
file (inline CSS, no scripts, no external assets, everything escaped). It contains:

* the **synthetic notice**, the generation time, the suite label, `config_hash` (hash of every
  scenario's canonical content plus the policy variant) and `scenario_versions`;
* the **environment**: Python version, OS family, architecture, CPU count, SQLite version, Keyladder
  version, git sha and whether the tree had uncommitted changes. No user names, host names or home paths;
* the **release gates** (below);
* per scenario: verdict (`pass`, `fail`, `error`, `skipped`), every check with `expected`, `actual`, a
  `reason` and its `gate`, the deterministic `observed` summary (per request: status, served deployment,
  attempt sequence and outcomes, plan order, rejection reasons; ledger states; upstream calls per
  deployment) and its 16-hex `route_fingerprint`, and stats (attempts, calls, ledger cost);
* timings, kept apart from verdicts: wall time, time inside the stub and the difference, per call.

Reports are redacted twice: they only ever contain fixture text and observations, and every string value
is passed through the gateway's secret scrubber with the home directory replaced by `~`.

## Release gates

From blueprint §13, computed from tagged checks:

| Gate | Computed as | Target |
|---|---|---|
| `route_eligibility_correctness` | passed / total `eligibility` checks: serving deployment, attempt sequence, plan order, expected rejection reasons, never-called and no-paid-call checks | 100% |
| `fallback_success` | passed / total `fallback` checks (routing checks of requests whose expected route has more than one attempt, or tagged `fallback`). This includes *not* falling back where that would be unsafe | 100% |
| `tool_call_preservation` | tool ids present and unique, arguments valid JSON matching the declared schema, `tool_calls`/`tool_use` finish reasons, ids identical in the follow-up turn on every attempt | 100% |
| `json_schema_validity` | content parses and matches the requested schema (subset validator: types, required, properties, `additionalProperties`, enums, bounds, `anyOf`/`oneOf`/`allOf`) | 100% |
| `routing_explanation_completeness` | the automatic explanation checks, plus trace counts and statuses | 100% |
| `budget_violations` | number of failed `budget` checks (admitted over a cap, spend over the allowed amount, dangling reservations, negative amounts, limits exceeded, wrong concurrency outcome counts) | 0 |
| `secret_leaks` | number of failed leak probes | 0 |
| `evaluation_reproducibility` | with `--check-reproducibility`: scenarios whose verdict *and* route fingerprint are identical on replay | 100% |
| `added_overhead_p50_p95` | wall time minus time inside the stub, sequential requests only, with count, max, mean and stdev | recorded |
| `cost_estimation_accuracy` | **not measured**: it needs provider-reported cost from real providers | — |
| `protocol_conformance` | shapes, status/error codes, headers, stream terminators and error events (extra, not a blueprint gate) | 100% |

A gate with no contributing check in a run is reported as `not_measured` with the reason, never as 100%.

## Policy A/B

`--compare-policy FILE` runs the same scenarios a second time with a variant applied on top of each
scenario's configuration:

```yaml
name: naive-fallback
route_overrides: {unknown_capability: allow, allow_paid_fallback: true, retry_uncertain: true, max_attempts: 10}
settings: {paid_usage_enabled: true}
routes: []        # optional whole-route replacements by name
```

`route_overrides` is merged into every route of the scenario, and into an explicit copy of each built-in
preset (`auto`, `free`, ...) a request names. The expectations stay the same: they encode the safety
invariants, so a check that fails under the variant is a mistake the variant made. The comparison
reports scenarios passed, eligibility mistakes, fallback correctness, tool-call preservation, budget
violations, leaks, upstream attempts, calls to paid deployments, ledger cost (synthetic prices), stub
overhead and median wall time, plus the scenarios whose checks differ and a one-line verdict
("X wins: a vs b safety mistakes").

Some protections cannot be switched off by any route setting: missing capabilities, unknown prices, key
scope and the attempt-counting rules are enforced by the engine itself. That is why the comparison
benchmark (see [benchmarks.md](benchmarks.md)) uses a separate naive client to show those mistakes.

## Determinism

* Fixed clock start, fixed fake secrets per scenario and credential, scripted upstream answers, and mock
  tool-call ids derived from the request content.
* Strategy scenarios use the dry-run simulator with a request id derived from the scenario and request
  ids, so the `weighted` seed is fixed. (The live gateway seeds `weighted` from its random request id,
  which is correct in production and the reason live weighted order is not asserted.)
* Concurrent requests are summarised as counts (statuses, served deployments, routes), not per-request
  order.
* `tests/evals/test_runner.py::test_runner_is_deterministic_on_replay` runs a subset that includes
  round-robin, weighted, circuit breaking, cooldown and 100-way concurrency twice and compares every
  observation. The full suite is replayed with `--check-reproducibility`.

## Admin API

All endpoints need the owner session cookie and the `X-CSRF-Token` header (and a same-origin `Origin` on
mutations), like the rest of `/admin/api`. Virtual keys are refused. Runs execute in the server process
as background tasks, isolated exactly like the CLI (temporary databases, scripted stub). Only the
`eval_runs` row (status, summary and the redacted report) and two audit events (`eval.run.start`,
`eval.run.delete`) are written to the gateway's own database.

| Endpoint | Purpose |
|---|---|
| `GET /evals/scenarios` | `{suite, available, items: [{id, version, category, title, description, tags, slow, requests, max_concurrency, digest}]}` |
| `POST /evals/runs` | body `{scenario_ids?, include_slow, check_reproducibility, compare_policy?, label}` → 202 run summary |
| `GET /evals/runs` | page of run summaries, newest first |
| `GET /evals/runs/{id}` | summary + `gates` + `report` (the full JSON report once finished) |
| `POST /evals/runs/{id}/cancel` | stop after the scenario in progress |
| `GET /evals/runs/{id}/report?format=json\|md\|html` | download (attachment, `default-src 'none'` CSP) |
| `GET /evals/compare?a=&b=` | comparison of two finished runs |
| `DELETE /evals/runs/{id}` | delete a finished run (audited) |

Limits: one run at a time (409 otherwise), at most 100 scenarios per run, and at most 2,000 simulated
client requests per run counting concurrency and every pass (400 otherwise). A run left `queued` or
`running` by a restart is marked `error` ("interrupted") on the next read. The server reads scenarios
from `evals/scenarios` of the working directory or the source checkout; a wheel install without that
directory reports `available: false`.

**Scenarios are files, by design.** There is no API to create, edit or delete datasets, cases or
scenarios; `GET /evals/scenarios` is read-only. A scenario is a versioned fixture that is reviewed in a
pull request, validated by `keyladder eval validate`, gated in CI and identified in every report by
`id@version` and a content digest. Editing one through the dashboard would let the expectations of a
release gate change without review, and would make a report impossible to reproduce from the
repository. To add or change a case, edit `evals/scenarios/<category>/*.yaml` and bump `version`.

## Limitations

* **Synthetic only.** No real provider is ever called, so real-provider availability, latency, prices,
  model quality and provider-side quirks are out of scope. Use a separate, explicitly approved manual
  suite for those.
* **In-process transport.** The stub is reached through `httpx` transports, not sockets. httpx timeouts
  are not applied by in-process transports, so the route's `stream_first_byte_timeout_ms` cannot be
  exercised here (the slow-first-token scenario checks the slow path completes; deadlines are enforced by
  the executor's own timer and are covered). Client disconnects mid-stream are not covered here; see
  `tests/integration/test_streaming.py`.
* **SQLite only.** Eval gateways always use SQLite. PostgreSQL admission is covered by the integration
  tests with `KEYLADDER_TEST_PG_URL`.
* **Timings** are from a fresh gateway per scenario, so most timed requests are the first (cold) request
  of their database. Use the benchmark for warm steady-state overhead. Timings never affect verdicts.
* **JSON Schema** is checked with a subset validator; unsupported keywords are ignored.
* **HTML in upstream error text** is kept (secrets scrubbed) inside JSON responses and traces; it is never
  served as `text/html`, and any consumer (the dashboard, these reports) must escape it.
* **Environment credentials.** Eval gateways (and the benchmark, which uses the same harness) start with
  the `KEYLADDER_CREDENTIAL__*` import turned off (`create_app(import_env_credentials=False)`), so the
  operator's keys are never read into their temporary databases. As a second line of defence, any
  credential found before a scenario is applied is deleted and a note is added to the result.
* The policy A/B can only loosen what routes can express; see "Policy A/B".
