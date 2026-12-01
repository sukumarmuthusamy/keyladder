# Quotas, limits and the usage ledger

Keyladder enforces limits **before** it calls a provider. Every upstream attempt is admitted atomically
against every limit that applies to it, and the result is recorded in one ledger (`usage_entries`). This
page describes what a limit is, how admission works, and what the gateway can and cannot know.

Code: `keyladder.quota.admission` (admission and settlement), `keyladder.quota.usage` (read side),
`keyladder.quota.windows` (window math), `keyladder.services.reconciler` (lease recovery).

## Limits

A limit is `{scope, metric, window, cap, reserve}`, managed in the dashboard, with
`POST /admin/api/limits`, or with `keyladder apply`.

| Field | Values |
|---|---|
| scope | `gateway` (everything), `project`, `key`, `provider` (slug), `credential`, `pool`, `model` |
| metric | `requests`, `input_tokens`, `output_tokens`, `total_tokens`, `cost_micro_usd`, `concurrent` |
| window | `minute`, `hour`, `day`, `month` (calendar windows in an IANA timezone with a reset offset), `rolling` (trailing N seconds), `none` (lifetime; required for `concurrent`) |
| cap | the maximum per window |
| reserve | part of the cap only reserve-entitled callers may use (see below); `0 <= reserve <= cap` |

Calendar windows reset at `reset_offset_minutes` after local midnight (day), the full hour (hour) or the
first of the month. Providers do not all reset at UTC midnight. For example, Gemini's daily free quota
resets at midnight Pacific: `window_kind: day`, `timezone: America/Los_Angeles`. Around DST changes a
day has 23 to 25 hours (see `quota/windows.py`).

In addition to explicit limits, **`credential.max_concurrency`** acts as an implicit `concurrent` limit on
that credential.

**Per-request cost ceiling.** Limits cap spend over a window; a ceiling caps a single request. Set
`max_cost_micro_usd` on a route config or on a virtual key (the lower one applies). Routing rejects any
paid candidate whose estimated maximum cost (input estimate plus the maximum output, at the model's
price, as in "What a request reserves") is above it, with the reason `cost_ceiling_exceeded`. Free
deployments are never affected, and a paid deployment with an unknown price is already refused
(`price_unknown`). The ceiling applies to each attempt; failed attempts are rarely billed, but a request
that falls back can be billed by more than one provider, so keep a `cost_micro_usd` limit as well.

### Which limits apply to an attempt

An attempt is one call to one deployment (a credential + model pair). All of these apply, if they are
enabled:

* every `gateway` limit;
* the limits of the caller's `project` and `key`;
* the limits of the deployment's `provider`, `credential` and `model`;
* the limits of the credential's `pool`, if it is in one;
* the credential's `max_concurrency`.

## Admission (all or nothing)

For each candidate, in plan order, the gateway runs **one database transaction**:

1. It finds every applicable enabled limit.
2. It locks those `limits` rows in ascending id order (`SELECT … FOR UPDATE` on PostgreSQL; SQLite takes the
   database write lock with `BEGIN IMMEDIATE`). When the credential has `max_concurrency`, the credential
   row is locked after the limits.
3. For each limit it computes the effective usage in the current window from the ledger.
4. It checks `used + requested <= cap - reserve`, or `<= cap` for a reserve-entitled caller.
5. It inserts **one** ledger row in state `reserved`, then commits.

If any limit fails, nothing is written, the candidate is recorded in the trace as
`limit_exhausted` (with the limit's name, used, cap, reserve and reset time), and the gateway moves to the
next candidate **without calling the provider**. A denied candidate does not consume one of the route's
`max_attempts`: that counter counts upstream dispatches. If every candidate is denied, the client receives
`429 quota_exhausted` with `Retry-After` set to the earliest time at which some candidate's failing limits
have all reset. That time is unknown for concurrency and lifetime limits; the header is then 1 second.

If the ledger database is unavailable, nothing is dispatched: `503 admission_unavailable`.

### What a request reserves

| Metric | Reserved amount |
|---|---|
| `requests`, `concurrent` | 1 |
| `input_tokens` | the conservative input estimate (`ceil(utf8_bytes/3)` per text, plus per-message overhead, 2,000 per image, and the tool schemas) |
| `output_tokens` | the attempt's output bound: the request's `max_tokens`/`max_completion_tokens`, else the model's `max_output_tokens`, else 4,096 |
| `total_tokens` | input + output bound |
| `cost_micro_usd` | the plan's estimated maximum cost (input estimate × input price + output bound × output price, rounded up) |

When the client did not set `max_tokens`/`max_completion_tokens`, the gateway sends the output bound
upstream as `max_tokens` (each adapter translates it to the provider's own field) for **paid** deployments
and for **every** attempt that an `output_tokens`, `total_tokens` or `cost_micro_usd` limit applied to. A
request's own lower bound is always kept. An attempt that only `requests` or `concurrent` limits apply to is
sent unchanged. A paid deployment with an unknown price is refused by routing (`price_unknown`) and also by
admission (defence in depth).

### How exact the limits are

* **`requests` and `concurrent` are hard guarantees.** Each admitted attempt reserves exactly 1 in the same
  transaction that checks the cap, so concurrent requests near a cap cannot overshoot it.
* **Token and cost limits are enforced against conservative reservations**, then settled with what the
  provider reports:
  * output is bounded by the `max_tokens` Keyladder sends, so a provider that honours it cannot exceed
    the reserved output. A provider that ignores it is recorded as reported (clamped only by the
    plausibility check below), and the overshoot shows in the ledger;
  * input tokens are an estimate (`ceil(utf8_bytes/3)` plus overheads). That is generous for most text,
    but it is not a strict upper bound for every tokenizer: CJK- or emoji-heavy text, or images that
    cost more than 2,000 tokens, can settle above the reservation;
  * cost follows from those token counts and the owner-entered price.

  So a token or cost cap can end slightly above its value when the settled usage of the last admitted
  requests exceeds what they reserved. Leave headroom (or a protected reserve) when a cap mirrors a hard
  provider-side limit.

### Protected reserve

`reserve` keeps part of a cap for important traffic. A caller may draw on it only when **both** the
project (`projects.may_use_reserve`) **and** the key (`virtual_keys.may_use_reserve`) allow it. Either flag
alone is not enough.

Example: a provider limit with cap 20 per day and reserve 5.

* A normal key is admitted while `used + 1 <= 15`. It gets exactly 15 requests.
* A reserve-entitled key (project and key both flagged) is admitted while `used + 1 <= 20`. After the
  normal key used 15, it can use the remaining 5.
* Nobody exceeds 20. Ledger rows admitted only thanks to the reserve have `uses_reserve = true`.

This is covered by `tests/integration/test_quota_admission.py::test_protected_reserve_20_with_5_reserved`.

### Quota pools

Several keys can draw on the **same provider-side account**. For example, Gemini API keys created in
one Google Cloud project share that project's quota. Adding keys does not multiply the quota. Put
those credentials in one **quota pool** and put the limit on the pool. Every ledger row carries the
credential's `pool_id`, so a pool limit counts every member credential together.

Example: a pool daily cap of 10 shared by two credentials admits exactly 10 requests in total, however
they are split between the credentials (`test_shared_pool_daily_cap_is_not_multiplied_by_keys`).

When a pooled credential reports `quota_exhausted`, the whole pool cools down (`quota_pools.cooldown_until`)
and every other credential of the pool is skipped for the rest of the request.

## Ledger states: estimated vs observed vs uncertain

Each attempt has exactly one ledger row:

| State | Counts toward limits | Meaning |
|---|---|---|
| `reserved` | reserved amounts | admitted, in flight (or the process died) |
| `settled` | **settled** amounts | finished; amounts replaced by what the provider reported |
| `released` | nothing | the provider never received the request (failed before send, refused by egress, cancelled before dispatch) |
| `uncertain` | reserved amounts | the provider may have processed and billed it (read timeout, client cancelled mid-stream without usage, lease expired while in flight) |

`usage_confidence` records the quality of a settled row:

* **`observed`**: the provider reported the usage.
* **`estimated`**: the provider reported none (for example a stream without usage, a broken stream,
  or a provider that does not report stream usage). The gateway's estimate is stored: the input
  estimate plus `ceil(output characters/3)`.

Failed attempts are settled according to the error policy (architecture section 6):

* A 429 or a 4xx client error is settled as **one request with zero tokens**: the provider counted the
  request.
* A connect error before sending is released.
* A read timeout is uncertain.

A stream that fails after output reached the client is settled with the partial (estimated) usage.

Cost is integer micro-USD, computed from the model's price and the settled tokens, rounded up.

### Bounds and implausible usage

Every ledger amount is bounded per row (CHECK constraint `ck_usage_entries_amounts_bounded`, migration
0003):

* token columns: at most 2^31 − 1;
* cost: at most 10^12 micro-USD ($1,000,000 per attempt);
* requests: at most 1,000,000.

Aggregation uses a wide type: `NUMERIC` on PostgreSQL and `TOTAL()` on SQLite. A sum can therefore never
overflow, so one bad row cannot make admission fail.

An upstream usage report above `max(4 × reserved amount, 10,000,000)` tokens per amount is treated as
**implausible**:

* the reported amount is clamped to that bound;
* the row is settled with `usage_confidence = estimated` and the note `implausible_usage: …`;
* the trace and the `x-keyladder-adjustments` header record `usage_clamped:<amount>`;
* the gateway logs an `implausible_usage` event.

Reservations are clamped to the same row bounds.

If the reconciler released a reservation whose lease expired, the attempt is handled as follows:

* **Before dispatch:** the attempt is skipped (`lease_lost`) and never sent untracked.
* **At settlement:** the observed usage is written as a separate `kind = adjustment` row (note
  `ledger_settle_lost`), so it is never silently dropped.
  Before writing it, the gateway re-reads the ledger: if this attempt's settlement already committed
  (for example the database acknowledged a commit too late and the write was retried), nothing is added,
  so the usage is never counted twice.

In a trace, an attempt's `ledger_state` is `settled` only once the settlement has committed. Until then,
or if it never commits, it reads `pending_settlement` and the row stays `reserved` for the reconciler.

### Leases and the reconciler

Every reservation has a lease: `now + remaining request deadline + 60 s`, or 15 minutes without a
deadline. Every 30 seconds the reconciler (a background task):

* **releases** expired reservations that were never dispatched (`dispatched_at IS NULL`). Nothing
  reached the provider; this covers a crash between admission and dispatch.
* marks expired reservations that **were dispatched** as **`uncertain`**. They keep counting.
* prunes traces past their retention (`trace_retention_days`) and audit events older than
  `audit_retention_days`. The ledger itself is never pruned.

**Streams never outlive their lease.** A dispatched row that turns `uncertain` frees its `concurrent`
slot, so this must not happen while an upstream connection is still open:

* a stream without a deadline renews its lease every 5 minutes while chunks keep arriving;
* every write to the client is bounded: by the route deadline (plus a 2-second grace for the final
  events), or, without a deadline, by a 60-second stall timeout. A client that stops reading while
  keeping the connection open is disconnected; the attempt ends as `cancelled` (adjustment
  `client_write_stalled` in the trace), the upstream stream is closed, and only then is the row moved to
  `uncertain`.

The owner resolves uncertain rows from the provider's own billing or usage page:

* `GET /admin/api/ledger/uncertain` lists them.
* `POST /admin/api/ledger/{id}/resolve` takes `{"action": "settle", "input_tokens", "output_tokens",
  "cost_micro"}` or `{"action": "release"}`. It works on `uncertain` rows, and on `settled` rows so the
  owner can repair a bad row. Amounts are bounded like every ledger row. The update is conditional on
  the state and amounts that were read: if the executor settled the row meanwhile, the call returns
  `409` and changes nothing. The resolution is audited, including the amounts before the change.
* `POST /admin/api/ledger/reconcile` runs a reconciliation pass immediately.

### Kill switch and revocation with requests in flight

Admission is where limits, the kill switch and key validity are enforced, so changing them affects the
next request, not the ones already admitted. A stream that has started when the kill switch is engaged or
its key is revoked finishes normally and is settled like any other request; new requests are refused at
once. The full rule and how to stop running streams immediately are in
[api.md](api.md#execution-semantics) ("Requests already running when access is cut").

## What the gateway cannot see

* **Usage outside Keyladder.** If the same API key is used elsewhere, the provider's quota drains
  without the ledger knowing. Limits are Keyladder's own accounting. The provider's `429` and
  `quota_exhausted` answers are the ground truth, and they put the deployment, credential or pool in
  cooldown.
* **Provider-side quota state.** Rate-limit headers (`x-ratelimit-*`, `anthropic-ratelimit-*`) are stored
  per deployment as `deployment_health.provider_ratelimit`, labelled `"source": "provider_reported"`. They
  are advisory: admission never uses them.
* **Exact token counts before the call.** Reservations use conservative estimates, and settlement
  replaces them with observed counts when the provider reports them.
* **Whether a timed-out or cancelled request was billed.** Those rows are `uncertain` and keep counting
  until the owner resolves them.
* **Real prices.** The bundled catalog has no verified prices (only the mock's zero price). Paid usage
  requires an owner-entered price, the gateway switch `paid_usage_enabled`, and the credential's
  `paid_allowed`.
