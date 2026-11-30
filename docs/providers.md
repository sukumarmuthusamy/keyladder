# Providers

> **Verification status, 2026-11-26.** We could not reach the official provider documentation
> hosts while writing this catalog. Every profile is therefore marked `documented_unverified`. Each
> fact comes from one of these sources:
>
> * second-hand search summaries of official pages;
> * third-party reports (always labelled as such);
> * stable API behaviour known before that date.
>
> We have not checked any provider against a live endpoint. Quirks and model facts are data in
> `src/keyladder/catalog/providers.yaml` and `models.yaml`, so you can correct them without code
> changes.

## Support table

| Provider | Slug | Adapter | Base URL | Adapter implemented | Mock-tested | Live-verified |
|---|---|---|---|---|---|---|
| OpenAI | `openai` | openai_compat | `https://api.openai.com/v1` | yes | yes (generic) | no |
| Anthropic | `anthropic` | anthropic (native Messages) | `https://api.anthropic.com/v1` | yes | yes | no |
| Google Gemini (OpenAI-compatible) | `gemini` | openai_compat | `https://generativelanguage.googleapis.com/v1beta/openai` | yes | yes (generic; Gemini 429 bodies covered) | free tier, 2026-11-30 (3 models chat; Gemini 2.5 refused for new users) |
| OpenRouter | `openrouter` | openai_compat | `https://openrouter.ai/api/v1` | yes | yes (generic) | `:free`, 2026-11-30 (1 model, all five probes) |
| NVIDIA NIM | `nvidia` | openai_compat | `https://integrate.api.nvidia.com/v1` | yes | yes (generic) | trial, 2026-11-30 (2 models) |
| Groq | `groq` | openai_compat | `https://api.groq.com/openai/v1` | yes | yes (generic) | free plan, 2026-11-30 (2 models) |
| Cerebras | `cerebras` | openai_compat | `https://api.cerebras.ai/v1` | yes | yes (generic) | no: 401 on 2026-11-30 (free access needs a card) |
| Mistral | `mistral` | openai_compat | `https://api.mistral.ai/v1` | yes | yes (generic) | no |
| DeepSeek | `deepseek` | openai_compat | `https://api.deepseek.com` | yes | yes (generic) | no |
| Together AI | `together` | openai_compat | `https://api.together.xyz/v1` | yes | yes (generic) | no |
| Cohere (compatibility API) | `cohere` | openai_compat | `https://api.cohere.ai/compatibility/v1` | yes | yes (generic) | no |
| Hugging Face router | `huggingface` | openai_compat | `https://router.huggingface.co/v1` | yes | yes (generic) | no: 402 on 2026-11-30 (free accounts need pre-paid credits) |
| SambaNova | `sambanova` | openai_compat | `https://api.sambanova.ai/v1` | yes | yes (generic) | no |
| Cloudflare Workers AI | `cloudflare` | openai_compat | `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1` | yes | yes (generic) | free plan, 2026-11-30 (2 models) |
| Ollama (local) | `ollama` | openai_compat | `http://127.0.0.1:11434/v1` (local, overridable) | yes | yes (generic) | no |
| Custom OpenAI-compatible | `custom_openai` | openai_compat | owner-supplied, egress-validated | yes | yes (generic) | no |
| Keyladder mock | `mock` | mock (openai_compat) | `http://127.0.0.1:8790/v1` | yes | yes | n/a |

"Mock-tested (generic)" means the profile's adapter type and quirk mechanisms are covered by tests
against a fake upstream. It does not mean we tested against that provider's real behaviour. "Live-verified" names
what was checked against the real API on 2026-11-30 with the owner's free keys; details, failures and the
bugs found are in [live-validation-results.md](live-validation-results.md).

## Quirks encoded (as documented, unverified on 2026-11-26)

| Provider | Quirk |
|---|---|
| OpenAI | `max_tokens` is renamed to `max_completion_tokens`, because reasoning models reject `max_tokens`. |
| Anthropic | Native adapter: `x-api-key` and `anthropic-version: 2023-06-01`. `seed`/`metadata` are dropped and recorded. `presence_penalty`, `frequency_penalty`, `logprobs` and `top_logprobs` are refused for this provider. `response_format` (JSON modes), `reasoning_effort` and `temperature > 1` are refused. When the client sends no `max_tokens`, the adapter defaults it to `min(4096, model max)`. System messages that appear mid-conversation are hoisted into the system prompt, and the trace shows this as `hoisted_system_messages`. |
| Gemini | Limits are per Google Cloud project, not per key: put keys from one project in one **quota pool**. Daily limits reset at midnight Pacific (`quota_reset_tz`). A per-minute 429 body mentions "quota" and "billing", so the classifier checks retry hints and per-minute wording before quota wording. `GET /models` returns ids as `models/gemini-2.5-flash`; the `model_id_prefix: "models/"` quirk strips that prefix when model lists are read (live-check, discovery), while requests keep the bare id (live listing, 2026-11-30). |
| OpenRouter | The attribution header `X-Title` is sent only if the owner opts in (`send_optional_headers`). `/models` is public, so credential checks use `/key` instead (endpoint from prior knowledge). Usage arrives in the final stream chunk. |
| Groq | `messages[].name` is dropped. `logprobs` and `top_logprobs` are refused for Groq. `logit_bias` passthrough is dropped. |
| Cohere | `metadata` is dropped; `top_logprobs` is refused. A search summary lists more unsupported parameters (`store`, `logit_bias`, `n`, ...); `n` is already limited to 1 gateway-wide. |
| Cerebras | Third-party sources claim 400s on `frequency_penalty`, `presence_penalty`, `logit_bias` and `parallel_tool_calls`. These are **not encoded** until verified. |
| Cloudflare | The `{account_id}` base-URL variable comes from the provider's `settings.account_id`: set it on the Providers page (Configure), with `PATCH /admin/api/providers/cloudflare` and `{"settings": {"account_id": "..."}}`, or with `KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID` (see [configuration](configuration.md)). Values are validated to `[A-Za-z0-9_-]{1,64}`. Until it is set, Cloudflare credentials are rejected with `provider_not_configured` and nothing is sent. The rendered URL is egress-checked before every dispatch, like an owner URL. The OpenAI-compatible `GET .../ai/v1/models` answers 405, so the key check uses `GET /client/v4/user/tokens/verify` and the model list comes from `GET /client/v4/accounts/{account_id}/ai/models/search?task=Text Generation` (`result[].name`). Both are declared as paths relative to the rendered base URL (`../` climbs one path segment, never leaving the host). Daily limits reset at 00:00 UTC (`quota_reset_tz: UTC`). |
| custom_openai | Stream usage is assumed unsupported, so usage is estimated, until configured otherwise. |

## Free tiers (rechecked 2026-11-30 for Gemini, Groq, NVIDIA, OpenRouter, Cloudflare, Cerebras, Hugging Face; others as of 2026-11-26)

These come from second-hand summaries of the official pages (the doc hosts were not reachable directly)
and from the owner's live model listings. The exact texts, with sources, are the profiles'
`free_tier_notes` in `catalog/providers.yaml`.

| Provider | What we know |
|---|---|
| Gemini | Free tier with per-project RPM/TPM/RPD limits, per model; RPD resets at midnight Pacific. Not every model has a free tier. Free-tier content may be used to improve Google products. |
| Groq | Free plan; limits apply per organization and per model (keys of one organization share them). Preview models can be discontinued at short notice. |
| Mistral | "Experiment" tier: 1 req/s, 500k tokens/min, 1B tokens/month. **API data on this tier may be used for training.** |
| NVIDIA | Free trial use of the hosted catalog for prototyping. Credits were replaced by per-model rate limits that NVIDIA does not publish; about 40 RPM is commonly reported. |
| OpenRouter | `:free` models: 20 requests/min, and 50 requests/day (1,000/day once $10 of credits has been purchased), shared by all `:free` requests of the account. |
| Cloudflare | 10,000 neurons/day for every model, reset at 00:00 UTC; on the free plan requests fail rather than bill. Models marked `require_workers_paid` need the paid plan (`free_tier: false`). |
| Cohere | Trial keys: 1,000 calls/month, not for production. |
| Cerebras | No free tier: the no-card free tier ended on 2026-07-21 (one-time starter credit with a payment method, now a pay-as-you-go Developer tier). Its models are marked `free_tier: false`. |
| Hugging Face | Monthly credits (about $0.10 free, $2 PRO), not a free tier; no router provider is marked free. Its models are marked `free_tier: null`, which routing treats as paid. |
| OpenAI, Anthropic, DeepSeek | No free API tier. |
| Together, SambaNova | Unknown. |

**The model seed contains no prices.** Pricing is `null` everywhere except the mock, because we
could not confirm current prices. Reported-but-unconfirmed figures are kept in `notes`. Paid routing
requires a known price, so paid traffic is denied until the owner enters one. This is fail-closed on
purpose.

## Error classification

Each adapter maps every failure to an `ErrorClass`; see `docs/architecture.md` section 6 for the
policy table.

**Authoritative signals only.** The classes that quarantine a credential or disable a deployment
(`auth_failed`, `permission_denied`, `model_not_found`) come only from an HTTP status or a structured
machine code. They never come from free-text substrings of a 400 body, which can echo client input.
Per-profile `quirks.error_rules` in providers.yaml are checked first; OpenRouter has rules for its
moderation 403 and its "no endpoints" 404.

**HTTP status (openai_compat):**

| Status / signal | Class |
|---|---|
| 401, or a structured code `invalid_api_key` / Gemini `details[].reason == API_KEY_INVALID` | `auth_failed` |
| moderation (`flagged`, `moderation`, OpenRouter `metadata.reasons`), even on a 403 | `content_filtered` |
| 402 | `quota_exhausted` |
| 403 (other) | `permission_denied` |
| 404 naming the model (structured `model_not_found`, the upstream model id, or model-not-found wording) | `model_not_found` |
| 404 "No endpoints found that support …" (OpenRouter) | `invalid_request` |
| other 404 | `upstream_unavailable` (circuit breaker, not a permanent disable) |
| 413 | `context_too_long` |
| 408 / 5xx / 3xx | `upstream_unavailable` (redirects are never followed) |

**Other 400 and 422 responses.** Free text can only select one of the non-escalating classes:

| Signal | Class |
|---|---|
| context-length wording (including Gemini "exceeds the maximum number of tokens") or structured `context_length_exceeded` | `context_too_long` |
| moderation wording | `content_filtered` |
| structured `model_not_found` code | `model_not_found` |
| anything else | `invalid_request` |

**In-stream error objects, and 200 bodies carrying `error`,** have no authoritative status. Only
structured codes escalate them: `rate_limit_exceeded`/`429` means `rate_limited`, and
`insufficient_quota`/`402` means `quota_exhausted`. Free text never triggers a credential cooldown;
everything else is `upstream_unavailable` (or context/moderation wording).

**429 responses** are checked in this order:

1. Structured `insufficient_quota`, a daily Gemini quota id (`QuotaFailure.violations[].quotaId`
   containing `PerDay`) or daily wording means `quota_exhausted`. When the profile has a
   `quota_reset_tz`, the cooldown lasts until local midnight in that zone; Gemini resets at midnight
   in America/Los_Angeles.
2. A per-minute quota id or wording, or a retry hint of 300 s or less (`Retry-After`, `retry-after-ms`,
   Gemini `RetryInfo.retryDelay`, or "retry in Ns"), means `rate_limited`.
3. Other quota, billing or credit wording means `quota_exhausted`.
4. Anything else is `rate_limited`.

**Transport failures**, by phase:

| Failure | Class |
|---|---|
| `ConnectTimeout` / `PoolTimeout` | `connect_timeout` (not sent) |
| `ConnectError` / `WriteError`, or an egress refusal | `connect_error` (not sent) |
| `ReadTimeout`, `ReadError` or `RemoteProtocolError` before any output | `read_timeout` (uncertain: the upstream may have billed) |
| any failure after the first output chunk was yielded | `stream_interrupted` |

**Response validation:**

| Problem | Class |
|---|---|
| invalid JSON, hostile nesting depth, a schema mismatch, or an oversized auxiliary body | `malformed_response` |
| a top-level `error` object, or `finish_reason: "error"` (even with `choices`) | classified error, never a success |
| EOF without `[DONE]`/`finish_reason`, before any output | `upstream_unavailable` (falls back) |
| EOF without `[DONE]`/`finish_reason`, after output | `stream_interrupted` |

**Anthropic error types:**

| Error type | Class |
|---|---|
| `overloaded_error`, `api_error`, or any 5xx whatever the type | `upstream_unavailable` |
| `rate_limit_error` | `rate_limited` |
| `authentication_error` | `auth_failed` |
| `permission_error` | `permission_denied` |
| `not_found_error` | `model_not_found` |
| `request_too_large` | `context_too_long` |
| `billing_error`, or a message that *starts with* "Your credit balance is too low" | `quota_exhausted` |
| "prompt is too long" wording | `context_too_long` |

For Anthropic, statuses 401/402/403/413/429 take precedence over the error type.

Upstream error text is scrubbed before it is stored or shown. The credential used, anything that
looks like a key or bearer token, and long opaque blobs are redacted. Newlines, C0/C1 controls and
Unicode bidi or format overrides are replaced, and the text is capped at 300 characters.

**Request headers.** Headers are merged case-insensitively and the auth header is set last, so exactly
one value (the real secret) is sent. Callers (`AdapterRequest.extra_headers`) may only set
`x-request-id`, `x-keyladder-request-id`, `traceparent` and `tracestate`, plus a profile's
`allowed_caller_headers`. Billing-relevant headers such as `OpenAI-Organization` or `OpenAI-Project`
are dropped unless the profile allows them.

**Rate-limit headers.** The adapters parse `x-ratelimit-{limit,remaining,reset}-{requests,tokens}`,
`anthropic-ratelimit-*`, `retry-after` (seconds or HTTP-date, capped at 1 h, never negative) and
`retry-after-ms` into a `RateLimitInfo` marked `provider_reported`.

## Egress (SSRF) protection

Owner-configured base URLs go through `keyladder.catalog.egress.validate_base_url`. It enforces:

* https only (http only for endpoints marked local **and** whose every address is local);
* no userinfo, query or fragment;
* no ambiguous numeric hosts;
* cloud metadata addresses and hostnames are **always** refused;
* link-local, multicast, reserved and unspecified addresses are always refused;
* "local" means loopback, RFC 1918 and IPv6 ULA only. These, and `.local`/`.internal` names, are
  refused unless the endpoint is local. CGNAT (100.64/10) additionally needs `allow_cgnat`.
* 6to4 addresses are judged by their embedded IPv4 address.
* Teredo, broadcast, 192.0.0.0/24 (including the OCI metadata address 192.0.0.192) and every other
  non-global range are always refused;
* every resolved address is checked;
* resolution failure is a refusal.

**Residual risk: DNS rebinding.** A hostname can resolve to a public address at validation time and
to a private one when the adapter connects. Pinning the resolved IP is out of scope for v0.1. The
mitigations in place are:

* validation runs at configuration time (the control plane must call `validate_base_url`), **and**
  again at connect time: the built-in adapters run `providers.http.EgressGuard` before every request,
  with a 30 s positive cache;
* bundled profile URLs are validated when the catalog loads;
* adapters never follow redirects;
* built-in provider hosts are fixed in the catalog;
* only the owner can create custom endpoints.

If you need a stronger guarantee, use a network-level egress allowlist.

## Third-party adapter plugins

Plugins register through the entry-point group `keyladder.providers`; see
`examples/provider_plugin/`.

* They are loaded only when the owner enables plugins, optionally with an allowlist.
* They cannot register over the built-in adapter types. This guards against accidents; it is not a
  security boundary.
* Allowlist entries are best written as `"<distribution>:<entry-point>"`. A bare name can be claimed
  by any installed distribution.
* **A plugin is arbitrary code inside the gateway process and receives decrypted secrets for
  credentials routed to it.** Install only plugins you would trust with every secret in the vault.
