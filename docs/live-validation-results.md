# Live validation results (2026-11-30)

On 2026-11-30 the owner ran Keyladder against real provider APIs with their own **free-tier** keys. This
page records what was checked, what happened, and the bugs it found. It is a record of one day: providers
change models, limits and error formats often, so treat every line as "true on 2026-11-30".

How the checks were made:

- `keyladder live-check` (see [live-validation.md](live-validation.md)): the free credential check and model
  listing for every key, then `--probe` on free models only, within its call caps. Probe results are the
  `verified` states in the bundled catalog, which carry `live_probe: "2026-11-30"` in
  `src/keyladder/catalog/models.yaml`.
- Requests through the running gateway (`/v1/chat/completions`, `/v1/messages`, `/v1/models`) to confirm
  routing, fallback, streaming and limits end to end.
- No paid usage was enabled. Paid models were only used to check that they are refused.
- Error bodies captured that day are committed, unchanged, in
  [`tests/dataplane/fixtures/provider_errors/live/`](../tests/dataplane/fixtures/provider_errors/live/README.md)
  and pinned by tests.

Not covered: OpenAI, Anthropic, Mistral, DeepSeek, Together, Cohere, SambaNova and Ollama were not
exercised live (no free keys, or paid only). Their catalog entries stay at `documented` at most. Vision
probes were not run.

## Per provider

### Groq

| Model | Result |
|---|---|
| `openai/gpt-oss-120b` | chat, streaming, tools, json_object and json_schema **verified** |
| `openai/gpt-oss-20b` | chat **verified** |
| `llama-3.3-70b-versatile` | 404 "does not exist or you do not have access to it" (already `retired` in the catalog) |

### NVIDIA (hosted API catalog)

| Model | Result |
|---|---|
| `minimaxai/minimax-m3.1-flash` | chat, streaming, tools, json_object and json_schema **verified** |
| `nvidia/nemotron-3.5-lightning-30b-a3b` | chat **verified** |
| `google/gemma-3-12b-it` | listed by `GET /models`, but chat returned HTTP 404; lifecycle set to `unknown` with a note |

### OpenRouter

| Model | Result |
|---|---|
| `nvidia/nemotron-3.5-super-vl:free` | chat, streaming, tools, json_object and json_schema **verified**; the response reported `cost: 0` |
| `google/gemma-4-31b-it:free` | rate limited upstream (429 "Provider returned error"); not probed |
| `openai/gpt-4o-mini` (paid) | refused **before dispatch**, with three reasons: `credential_paid_not_allowed`, `paid_disabled`, `price_unknown` |

### Cloudflare Workers AI

| Model | Result |
|---|---|
| `@cf/meta/llama-3.3-70b-instruct-fp8-fast` | chat **verified** |
| `@cf/google/gemma-4-26b-a4b-it` | chat and streaming **verified**; tools and JSON inconclusive under the old 16/32-token probe budget (a reasoning model) |

This only worked after the `account_id` fix below.

### Google Gemini (two keys, two separate Google accounts, no billing)

| Model | Result |
|---|---|
| `gemini-3.5-flash-lite`, `gemini-3.5-flash`, `gemini-3.1-flash-lite` | chat answered on **both** keys, so the free tier is real for them: catalog `free_tier: true`, chat **verified** (the last two were added to the catalog) |
| `gemini-2.5-flash`, `gemini-2.5-flash-lite`, `gemini-2.5-pro` | 404 "This model … is no longer available to new users": catalog lifecycle `deprecated` |
| `gemini-3.8-flash`, `gemma-4-31b-it` | 503 "currently experiencing high demand" (transient); states unchanged |

### Hugging Face Inference Providers

HTTP 402 "Purchase pre-paid credits to continue using Inference Providers…" on a free account: free
accounts cannot use the router in practice. Recorded in the provider's `free_tier_notes`.

### Cerebras

HTTP 401 `wrong_api_key`: free access now needs a payment method (already in the provider notes).

## Through the gateway

All against real providers, with the free keys above:

- The `auto` route fell back from `gemini-2.5-flash` (404, now `model_not_found`) to Groq, and the answer
  came back normally.
- Tools, `json_schema` output, streaming (29 SSE events), the Anthropic-compatible `/v1/messages` and
  `/v1/models` all worked.
- A project `requests` cap of 2 per day: the third request got `429 quota_exhausted` with **zero** upstream
  attempts, and the ledger showed exactly 2 of 2.

## Bugs found and fixed

Each of these was invisible to the mock-based test suite and is now covered by tests.

1. **No way through an outbound proxy.** The validation host reaches the internet only through an HTTPS
   proxy, and Keyladder deliberately ignores `HTTPS_PROXY` (provider calls carry keys). Added explicit
   `KEYLADDER_UPSTREAM_PROXY` and `KEYLADDER_UPSTREAM_CA_BUNDLE` (loopback providers bypass the proxy; see
   [configuration.md](configuration.md#upstream-proxy)).
2. **Cloudflare's `{account_id}` was never filled in.** The profile's URL template was only rendered with
   dummy values at catalog load, so every Cloudflare request would have gone to a URL with a literal
   `{account_id}`. It now comes from the provider's `settings.account_id` (dashboard, admin API or
   `KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID`), with the same value rule as the template renderer; until
   it is set, Cloudflare is never dispatched to (`provider_not_configured`).
3. **Cloudflare's `GET …/ai/v1/models` answers 405.** The credential check and model listing failed. They
   now use the token-verify endpoint and the account's model search.
4. **Gemini's `models/` prefix.** `GET /models` lists `models/gemini-…` while requests use the bare id, so
   drift reports listed every model as both missing and unknown. The prefix is stripped when reading
   listings.
5. **A stale catalog.** Several seeded model ids were gone upstream and current ones were missing. The
   catalog was refreshed from the live listings; vanished models are kept as `retired` so existing rows
   stop routing.
6. **The dispatch egress check was not proxy-aware.** Owner and rendered URLs are re-checked with DNS
   before dispatch, but behind the proxy this host cannot resolve provider names, so Cloudflare was refused
   as `unresolvable`. In proxy mode an unresolvable *public* name now passes on name checks alone; IP
   literals, local names and metadata hosts are still refused (see the
   [threat model](security/threat-model.md)).
7. **Probe budget and misclassification.** With 16/32-token budgets, reasoning models (Groq gpt-oss,
   Cloudflare Gemma 4) stopped at `finish=length` before answering, and Groq's resulting 400 "Failed to
   validate JSON … `failed_generation`" was recorded as JSON *unsupported*. Budgets are now 128 (chat,
   streaming), 256 (tools, JSON) and 64 (vision); only an explicit feature rejection counts as
   unsupported; generation failures are inconclusive; `--reprobe` re-tests probe-recorded `unsupported`
   states (never documented ones).
8. **Gemini 2.5 is not available to new users.** Its 404 ("no longer available to new users", in a JSON
   list wrapper) was classified `upstream_unavailable`, as for a misrouted endpoint, so the deployment kept
   tripping its circuit instead of being disabled. It is now `model_not_found`, and the catalog marks the
   three 2.5 models `deprecated`.

## What this does not establish

- One successful probe per capability, on one day, through one key. It does not show reliability, rate
  limits under load, or behaviour on other accounts or regions.
- Free-tier limits were not measured; the caps in
  [`examples/free-tier-ladder.yaml`](../examples/free-tier-ladder.yaml) come from the providers' notes and
  are deliberately conservative.
- Prices were not checked. Catalog prices stay empty, so paid routing stays off until you enter prices you
  trust.
