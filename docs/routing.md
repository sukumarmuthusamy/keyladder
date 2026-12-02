# Routing

Keyladder's router is a pure function (`keyladder.routing.engine.plan`). It takes the request's
requirements, the `model` the client asked for, an immutable snapshot of credentials/models/health, the
caller's key context, the current time and a seed, and returns an ordered **plan** plus a reason for
every candidate it rejected. It does no I/O, so the dry-run simulator calls the same code and gets the
same answer.

```python
from keyladder.routing.engine import plan
from keyladder.routing.requirements import derive_requirements

p = plan(derive_requirements(request), request.model, snapshot, ctx, now, seed)
for line in p.explain():
    print(line)
```

## Precedence

Highest first. Nothing lower in the list can widen what a higher step allowed.

1. **Hard security constraints.** These are the kill switch, key endpoint/route/model scope, credential
   allowed-projects and allowed-models, and the paid-usage master switch.
2. **Route resolution.** `model` is matched in this order:
   1. an **alias** (an owner route, or a built-in preset);
   2. `provider/model_id`, when the prefix is a known provider slug and that provider has the model;
   3. an exact `model_id` on any provider. Ids may themselves contain `/`, for example
      `openai/gpt-oss-120b`, which Groq and Hugging Face both serve. To remove ambiguity, write
      `groq/openai/gpt-oss-120b`.

   Anything else returns `model_not_found`, or `model_not_served` when the name is a known model
   (catalog or owner-added) that no enabled credential serves; its message says what is missing, e.g.
   "add a groq credential". A concrete model is a **pin**: only that model's
   deployments are candidates, with no fallback to another model.
3. **Candidate expansion.** Targets are expanded in the order they are listed. Within a target,
   deployments are ordered by the total order
   `(credential.priority, rank_within_credential, credential.id, model.id, deployment id)`, where a
   lower priority value is tried first. Plans therefore never depend on the order of
   `snapshot.deployments`. Duplicate deployments are dropped after their first appearance.
   An empty target `{}` matches every deployment.
4. **Filters.** Every rejection records one or more stable reason codes (listed below).
5. **Ranking** by the route's strategy, with ties broken by the step-3 order.
6. **Execution** is done by the integration layer, within `max_attempts` and `deadline_ms`.
   * After each failure it applies the fallback policy (`keyladder.providers.base.fallback_action`).
   * It picks the next candidate with `plan.remaining_after(failed, decision, history=...)`. That call
     skips the failed credential's other deployments after an auth failure or credential cooldown, and
     the pool's deployments after a pool cooldown.
7. **Overrides** (the `keyladder` request field or `x-keyladder-*` headers) can only narrow routing.
   This is enforced structurally: the plan is evaluated without overrides and with them, and a
   candidate survives only if both accept it.
   They can pin a provider, lower `max_attempts`, disable fallback (`max_attempts=1` and no model
   fallback) or force free-only. An override can never raise attempts, enable paid usage, lift a
   free-only route, or add credentials.

## Capabilities

Each model carries one state per capability. The possible states are `verified` (set by a probe),
`documented`, `inferred`, `unknown` and `unsupported`.

| Required capability state | Default route | Route `unknown_capability: allow` |
|---|---|---|
| verified / documented | accepted | accepted |
| inferred / unknown | rejected (`capability_unknown:<cap>`) | accepted |
| unsupported | rejected (`missing_capability:<cap>`) | rejected |

There is one exception: `chat` in state `inferred` is accepted, because a model that a provider's
chat-completions `/models` endpoint lists is inferred to chat. If a route does not set
`unknown_capability`, the gateway policy `unknown_capability_policy` applies; it defaults to `reject`.

The capabilities a request requires come from `derive_requirements`:

| Request feature | Capability |
|---|---|
| always | `chat` |
| `stream: true` | `streaming` |
| `tools` present and `tool_choice != "none"` | `tools` |
| `tool_choice: "required"` or a named function | `tool_choice` |
| explicit `parallel_tool_calls: true` | `parallel_tools` (omitting the field does not require it) |
| `response_format.type == json_object` / `json_schema` | `json_object` / `json_schema` |
| an `image_url` part in a user message | `vision` |
| `reasoning_effort` set and not `"none"` | `reasoning` |
| assistant `tool_calls` or `tool` messages in the history, or `tools` with `tool_choice: "none"` | `tools` (the body still carries tool material) |
| the last message is an assistant text message (prefill) | `assistant_prefill` |

**Context window.** The router rejects a deployment when
`estimated_input_tokens + requested_max_output > context_window` (`context_window_exceeded`). When the
context window is unknown and the estimated input exceeds 8,192 tokens, the deployment is treated as
an unknown capability (`capability_unknown:context_window`). The input estimate is deliberately
conservative: `ceil(utf8_bytes/3)` per text, plus 4 tokens per message, 8 per request, a flat 2,000
per image, and the JSON size of tool schemas. A requested max output larger than the model's
`max_output_tokens` is rejected as `max_output_exceeded`.

## Paid and free

* A deployment is **paid** in any of these cases:
  * `model.free_tier` is not `true` (a `free_tier` of `null` counts as paid);
  * the credential is billing-enabled (`billing: "paid"`), even on a free-tier model;
  * the credential's billing is `"unknown"` and the model has non-zero pricing.
* A paid deployment needs all three of the following:
  * the gateway's `paid_usage_enabled`, which is off by default (otherwise `paid_disabled`);
  * `credential.paid_allowed` (otherwise `credential_paid_not_allowed`);
  * known pricing (otherwise `price_unknown`).
* **A free request never silently becomes paid.** If any free candidate passes every filter except
  transient ones (circuit open or busy, cooldown, limit exhausted), every paid candidate also gets
  `paid_fallback_not_allowed`. The route has to opt in with `allow_paid_fallback: true` to change
  this.
* For paid candidates, `enforce_max_output_tokens` is the `max_output` used for the ceiling. The
  executor passes it to the adapter, which sends it upstream when the client set no maximum, so the
  ceiling is a true upper bound.
* The cost ceiling in each plan entry is
  `ceil(input_est × input_rate + max_output × output_rate)` in integer micro-USD.
  * `max_output` is the request's value, or else the model's `max_output_tokens`, or else 4,096.
  * A free deployment with no price is 0. A paid deployment with no price is `null`.

## Health

`keyladder.routing.health` is a pure state machine over `HealthSnap`.

* **Closed → open.** The circuit opens after 3 consecutive circuit-class failures. These are
  `upstream_unavailable`, `connect_error`, `connect_timeout`, `read_timeout`, `malformed_response` and
  `stream_interrupted`. It stays open for `30 s × 2^trips`, capped at 600 s.
* **Open → half-open.** The circuit becomes half-open when `opened_until` passes. In half-open, the
  deployment is offered as a single probe: the plan marks it `probe=True` and keeps its normal
  position. The integration layer claims the probe with `try_claim_probe`, a compare-and-set that
  returns `(health, claimed)`. While the probe is in flight, any other plan rejects that deployment
  with `circuit_half_open_busy`.
  * A probe older than `probe_lease_s` (300 s) is treated as abandoned.
  * Every failure outcome releases the slot, including `cancelled` and client errors, so the slot
    can never wedge. A probe success
  closes the circuit and resets the backoff. A probe failure reopens it with a doubled window.
* **Rate limits** (`rate_limited`) put the deployment in cooldown for the Retry-After duration. With
  no Retry-After the cooldown is 30 s, and it is capped at 1 h. Rate limits never move the circuit.
* **Quota exhaustion** puts the credential in cooldown, or the pool if the credential belongs to one.
  The duration is the provider's hint, or 1 h by default, capped at 48 h.
* **`auth_failed` / `permission_denied`** quarantine the credential until it is re-validated.
  `model_not_found` disables the deployment until it is re-validated.
* `invalid_request`, `context_too_long`, `content_filtered` and `cancelled` leave health unchanged.

## Strategies

Every strategy is deterministic for a given snapshot, `seed` and counter.

| Strategy | Order |
|---|---|
| `priority` | The step-3 order. |
| `round_robin` | The survivors rotated by `round_robin_counters[route] % n`. The counter is persisted by the integration layer. |
| `weighted` | Weighted shuffle without replacement (Efraimidis–Spirakis) with `random.Random(seed)`. The weight is the target's `weight` (default 1). |
| `latency` | Ascending EWMA latency. A deployment with no data gets the **median** of the known values (a neutral prior, not "fastest"). |
| `cost` | Ascending estimated maximum cost; free deployments are 0 and unknown sorts last. |
| `reliability` | Descending Laplace-smoothed success rate `(s+1)/(s+f+2)`. A deployment with no data scores 0.5. |

## Route configuration (version 1)

```json
{
  "version": 1,
  "description": "Agent ladder",
  "strategy": "priority",
  "targets": [
    {"provider": "gemini", "model": "gemini-2.5-flash", "credentials": ["Gemini Primary", "Gemini Secondary"]},
    {"provider": "nvidia"},
    {"model": "google/gemma-4-31b-it:free"},
    {"provider": "groq"}
  ],
  "filters": {
    "free_only": true,
    "min_quality_tier": null,
    "providers_allow": null,
    "providers_deny": [],
    "require_capabilities": []
  },
  "max_attempts": 4,
  "deadline_ms": 60000,
  "allow_model_fallback": true,
  "allow_paid_fallback": false,
  "unknown_capability": "reject",
  "retry_uncertain": false,
  "stream_first_byte_timeout_ms": 30000,
  "max_cost_micro_usd": null
}
```

* `credentials` filters the target by credential name or id. Order within a target is always
  credential priority; to force a different order, use separate targets.
* `max_attempts` defaults to 3 and has a hard cap of 10. `weight` is only accepted with
  `"strategy": "weighted"`.
* `allow_model_fallback: false` keeps only the first eligible model's deployments. The others get
  `model_fallback_disabled`. "First eligible" ignores transient state: while the first model cools
  down, the plan is empty rather than switching models.
* `filters.require_capabilities` lists capabilities every candidate must have, whatever the request
  asks for (`chat`, `streaming`, `tools`, `tool_choice`, `parallel_tools`, `json_object`, `json_schema`,
  `vision`, `reasoning`, `embeddings`, `assistant_prefill`). They are checked like the request's own
  requirements, so `unknown_capability` applies to them too.
* `max_cost_micro_usd` is a per-request cost ceiling: a paid candidate whose estimated maximum cost is
  above it is rejected with `cost_ceiling_exceeded`. A virtual key can carry its own ceiling; the lower
  one applies. Free deployments are never affected. See [quotas.md](quotas.md#limits).
* `retry_uncertain: true` allows fallback after a `read_timeout`. Be aware that the first provider
  may already have processed and billed that request.

### Drafts and publishing

Owner routes are versioned. In the dashboard you edit a **draft**, which never affects traffic, compare
it with the published version, dry-run it with "Simulate draft" (`POST /admin/api/simulate` with
`route_config`), and publish it with a comment. Publishing validates the draft and runs synthetic checks
(plain chat, tools, strict JSON, stream). Every check must find an eligible candidate, and each says why
when it does not. A route that is narrow on purpose (say, text-only models with no tool calling) can be
published with the checks it cannot pass waived; the waiver is recorded in the audit log, and a draft that
routes nothing is refused whatever is waived. Rollback points the route at any earlier version. `keyladder apply`, `POST /routes` and
`PATCH /routes/{id}` with `config` publish directly. Details in [api.md](api.md) and
[ADR 0010](adr/0010-route-drafts-and-publishing.md).

### Built-in presets

An owner route with the same name replaces the preset.

| Name | Meaning |
|---|---|
| `auto` | Every enabled deployment, strategy `priority`. |
| `free` | `auto` with `filters.free_only`. |
| `fast` | Strategy `latency`. |
| `cheap` | Strategy `cost`. |
| `reliable` | Strategy `reliability`. |
| `reasoning` | Strategy `priority`, `filters.require_capabilities: ["reasoning"]`: only models with documented (or verified) reasoning support. |
| `exact` | Strategy `priority`, `filters.require_capabilities: ["json_schema"]`, `unknown_capability: "reject"`: strict structured output. It never falls back to a model without documented `json_schema` support, even when the gateway policy allows unknown capabilities. |

The blueprint called these profiles `agent-fast`, `agent-balanced`, `agent-deep` and `agent-exact`. The
presets keep the existing one-word names (`fast`, `auto`, `reasoning`, `exact`); see
[ADR 0010](adr/0010-route-drafts-and-publishing.md).

### Example: the strict multi-key ladder

Five credentials with priorities 1 to 5: Gemini Primary, Gemini Secondary, NVIDIA, OpenRouter
(`:free` model) and Groq. Under `model: "auto"`, a request is planned in exactly that order.

* If Gemini Primary is disabled, rate-limited, in cooldown or circuit-open, Gemini Secondary moves to
  the top. The plan records the reason, for example
  `rejected: gemini/gemini-flash via Gemini Primary [target 0] reasons: cooldown`.
* When the cooldown expires, or the half-open probe succeeds, Primary is first again.

## Reason codes

Each rejected candidate carries one or more of the following codes.

| Code | Meaning |
|---|---|
| `kill_switch` | The gateway kill switch is engaged; the plan error is `kill_switch`. |
| `override_provider_pin` | The request override pinned a different provider. |
| `provider_denied` | The route's `providers_allow`/`providers_deny` excludes the provider. |
| `model_not_allowed_for_key` | The key/project `allowed_models` excludes the model, or the key is restricted to `allowed_routes` with no `allowed_models` and the request pins a concrete model. |
| `credential_project_denied` | The credential's allowed projects exclude this project. |
| `provider_not_configured` | The provider's base URL has a variable that is not set (e.g. Cloudflare's `settings.account_id`); a plan note names the setting. |
| `credential_disabled` / `credential_expired` | The credential is disabled, or `expires_at <= now`. |
| `credential_model_denied` | The credential's allowed models exclude the model. |
| `credential_quarantined` | An auth failure quarantined the credential and it has not been re-validated. |
| `model_disabled` / `model_retired` | The model's state excludes it. |
| `deployment_disabled` | A `model_not_found` disabled the deployment until it is re-validated. |
| `missing_capability:<cap>` | The required capability is `unsupported`. |
| `capability_unknown:<cap>` | The required capability is inferred or unknown (including `context_window`). |
| `context_window_exceeded` / `max_output_exceeded` | The request does not fit the model's limits. |
| `free_only` | A free-only route or override excluded a paid deployment. |
| `quality_below_floor` | The model's `quality_tier` is below the route minimum, or unknown. |
| `paid_disabled` / `credential_paid_not_allowed` / `price_unknown` | The paid-usage rules above failed. |
| `cost_ceiling_exceeded` | A paid candidate's estimated maximum cost is above the route's or the key's `max_cost_micro_usd`. |
| `paid_fallback_not_allowed` | A free candidate exists and the route did not allow paid fallback. |
| `model_fallback_disabled` | The route or override disabled model fallback. |
| `circuit_open` / `circuit_half_open_busy` | The circuit breaker excludes the deployment. |
| `cooldown` | A deployment, credential, pool, model or provider cooldown is in the future. |
| `limit_exhausted` | The snapshot's `exhausted_scopes` (limit pre-check) contains the deployment's scope. |

Some failures apply to the whole plan rather than to a candidate. They appear as `plan.error.code`:

| Code | Meaning |
|---|---|
| `model_not_found` | `model` matched no alias and no model. |
| `model_not_served` | `model` is a known model that no deployment serves (no credential for its provider, not assigned to one, or disabled). |
| `route_not_allowed_for_key` | The alias is not in the key's `allowed_routes`. |
| `kill_switch` | The gateway kill switch is engaged. |
| `no_eligible_candidates` | Every candidate was rejected. |
