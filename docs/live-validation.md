# Live validation with your own keys

`keyladder live-check` confirms that your real provider keys work, and (optionally) that the models you
plan to use really support the features Keyladder routes on: tools, JSON output, streaming. It runs on your
machine, with your keys, and it never runs on its own. It is not part of CI or the test suite.

There are two steps:

1. **The free check (no inference).** It asks each provider "is this key valid, and which models do you
   list?" No completion is sent.
2. **Capability probes (`--probe`), opt-in.** A few tiny requests to free models only. You see the exact plan
   first, and nothing is sent until you confirm it.

## 1. Put your keys in your environment

Keys stay on your machine. Use placeholders like the ones below and replace them with your real keys. Never
paste a key into a chat, an issue or a shared file.

The variable name is `KEYLADDER_CREDENTIAL__<PROVIDER>__<NAME>`. `<PROVIDER>` is the provider slug in
capitals; a hyphen in a slug becomes `_`, so `nvidia-nim` becomes `NVIDIA_NIM`. `<NAME>` is any label you
like.

**bash / zsh (Linux, macOS)**

```bash
export KEYLADDER_CREDENTIAL__GROQ__PERSONAL='gsk_REPLACE_ME'
export KEYLADDER_CREDENTIAL__OPENROUTER__MAIN='sk-or-REPLACE_ME'
export KEYLADDER_CREDENTIAL__GEMINI__PERSONAL='AIza_REPLACE_ME'
```

**PowerShell (Windows)**

```powershell
$env:KEYLADDER_CREDENTIAL__GROQ__PERSONAL = 'gsk_REPLACE_ME'
$env:KEYLADDER_CREDENTIAL__OPENROUTER__MAIN = 'sk-or-REPLACE_ME'
$env:KEYLADDER_CREDENTIAL__GEMINI__PERSONAL = 'AIza_REPLACE_ME'
```

Then start Keyladder once (`keyladder serve`, then stop it with Ctrl-C). Starting imports the keys,
encrypted, into the database. After that you can remove the variables from your shell. Alternatively, add
the keys in the dashboard under **Credentials**.

The provider slugs are listed on the dashboard's **Providers** page, and in `GET /admin/api/providers`.

## 2. Run the free check first

```bash
keyladder live-check
```

For every enabled credential this does the following:

- Checks the key with the provider's documented no-cost endpoint (usually the model listing).
- Lists the provider's models and compares them with Keyladder's catalog:
  - **missing upstream**: catalog models the provider no longer lists. Their ids changed or the models
    were retired, so routing to them would fail. Models the catalog already marks `retired` are not
    listed here. Listing ids are normalised first (Gemini's `models/` prefix is stripped).
  - **not in the registry**: models the provider lists that Keyladder does not know yet.
- Records the result on the credential (last validated, healthy or quarantined), as the dashboard's
  **Test** button does. Add `--no-write` to record nothing.

Cost: **zero inference**. At most two lightweight requests per credential: a key check and a model
listing. On many providers both use the same endpoint.

Useful filters:

```bash
keyladder live-check --provider groq
keyladder live-check --credential groq/personal
keyladder live-check --json        # machine-readable
```

## 3. Look at the probe plan (`--dry-run`)

```bash
keyladder live-check --probe --dry-run
```

This prints, for each planned call:

- the credential;
- the model;
- the probe (`chat`, `streaming`, `tools`, `json_object`, `json_schema`, and `vision` with
  `--include-vision`);
- the estimated tokens.

It also prints the total. **Nothing is sent.**

What gets planned:

- **Only free calls.** Live-check uses the same paid rule as routing. A probe counts as paid, and is
  refused, if any of these holds:
  - the model is not marked free (`free_tier: true`), or its free tier is *unknown*;
  - the credential's **billing** is `paid` (a key with billing enabled, where even "free" models may be
    billed);
  - the credential's billing is `unknown` and the model has a non-zero price.

  Set a key's billing in its credential form on the dashboard's Providers page. To probe a paid row
  anyway, you need `--allow-paid` **and** the gateway setting *paid usage enabled* **and** that
  credential's *paid allowed* option. The plan then marks each such row `PAID` with the reason, and prints a loud warning.
  Leave this alone unless you mean it.
- **Only useful probes.** Capabilities documented as unsupported, and those already verified, are skipped.
  `--reprobe` repeats verified ones, and also re-tests an `unsupported` state that **a probe recorded**
  (source `live_probe`; it may have been an artefact of an earlier, smaller budget). A capability
  *documented* as unsupported (by the catalog or by you) is never probed, not even with `--reprobe`.
- **Which models.** Models you assigned to the credential, otherwise every catalog model of that provider
  that the free check found upstream. Pick exact models with `--model provider/model_id` (repeatable).
- **Hard caps** (per run):

  | Cap | Default | Change it with |
  |---|---|---|
  | Calls per run | 20 (absolute maximum 100) | `--max-calls` |
  | Calls per provider | 6 | `--per-provider` |
  | Gap between two calls to one provider | at least 2 s | `--delay` |

  Probes that do not fit are listed as skipped, with the reason.

### Estimated size, from the defaults

| Setup | Probe calls at most | Time at least | Tokens at most |
|---|---|---|---|
| 1 provider | 6 | about 10 s | about 210 input, 1,152 output |
| 3 providers | 18 | about 30 s (calls run one at a time) | about 630 input, 3,456 output |
| 4 or more providers | 20 (total cap) | about 35 s | about 670 input, 3,712 output |

- **Time:** calls run one at a time. 6 calls to one provider, with 2 s between them, take at least 10 s
  plus the providers' response times.
- **Tokens:** the input figures are Keyladder's rough estimates, and the output figures are the
  `max_tokens` limits, so real use is usually lower.
- **Token limits per call:** `chat` and `streaming` use `max_tokens` 128; `tools`, `json_object` and
  `json_schema` use 256; `vision` uses 64. Each prompt is a single short sentence. The output limits are
  larger than the answers need because reasoning models (for example Groq's gpt-oss or Cloudflare's
  Gemma 4) spend output tokens on hidden reasoning first: with the old 16/32-token limits they stopped at
  `finish=length` with no answer, and a JSON probe "failed to validate". The 1-provider row is 5 probes on
  one model (128 + 128 + 256 + 256 + 256) plus one `chat` on the next.

These numbers come only from Keyladder's caps. They say nothing about your provider's own limits or free
quota; check those in the provider's console.

## 4. Run the probes (`--yes`)

Start small:

```bash
keyladder live-check --probe --max-calls 5 --per-provider 3            # asks before sending
keyladder live-check --probe --max-calls 5 --per-provider 3 --yes      # no question
```

Without `--yes`, Keyladder shows the plan and asks once. If the terminal is not interactive (or you use
`--json`), it refuses rather than guessing.

During the run:

- Calls go one at a time, through the same adapter and egress checks as real traffic.
- At the **first** rate-limit or quota error, Keyladder stops calling that provider for the rest of the run,
  and shows the provider's `Retry-After` if it sent one. Wait at least that long before trying again.
- An authentication error stops that credential. A "model not found" stops that model.
- **No probe is ever retried.**

## 5. Read the results

Each probe row shows its result, the finish reason, the response *length* in characters, and the error class
if there was one. The prompt and the response text are never printed, and neither are your keys.

| Result | Meaning | Recorded |
|---|---|---|
| `verified` | the model did it (answered, streamed, called the tool, returned valid JSON) | capability = `verified`, source `live_probe`, with the time |
| `unsupported` | plain chat worked, but the same request with this feature was rejected with a 400/422 that **explicitly** says the feature or parameter is not supported (for example "does not support tools", "unknown parameter") | capability = `unsupported` |
| `inconclusive` | it answered but not as asked (no tool call, truncated or invalid JSON), or a 400/422 reported a *generation* failure rather than a feature rejection (for example Groq's "Failed to validate JSON … `failed_generation`", or `tool_use_failed`) | nothing; the state is unchanged |
| `error` | network, rate limit, server error, ... | nothing |
| `not_run` | skipped because of a stop rule or a cap | nothing |

Recorded states are stored as owner overrides on the model. Routing uses them straight away. A catalog
update never overwrites them. Each one also writes an audit entry (`model.capability_probe`).
`--no-write` records nothing.

## What Keyladder never does automatically

- It never runs live checks in CI, in tests, or on a schedule. Only you start them.
- It never sends inference without `--probe` **and** your confirmation (or `--yes`).
- It never sends a probe that routing would treat as paid (a paid or unknown-free-tier model, a
  billing-enabled key, or unknown billing with a priced model) unless all three switches are on.
- It never retries a failed probe, and never continues calling a provider that has rate-limited it.
- It never fetches or changes **prices**. Pricing stays what you enter.
- It never prints, logs or uploads your keys, the prompts or the model output.
