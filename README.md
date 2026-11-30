# Keyladder

Keyladder is a local-first gateway for LLM API keys. You give it the keys you already have — several per
provider if you like — and put them on a ladder: which key to try first, which next, and what each one is
allowed to spend. Your apps talk to one OpenAI-compatible endpoint with their own virtual keys, and
Keyladder decides, for every request, which provider key and model can serve it without breaking a limit
or quietly spending money.

It is built for one person or a small team running several projects and agents on a mix of free tiers and
paid accounts, who wants to know *why* a request went where it went.

![The credentials ladder](docs/images/credentials-ladder-light.png)

> **Status:** pre-1.0. Everything below is implemented and covered by automated tests against scripted mock
> providers. Groq, NVIDIA, OpenRouter, Cloudflare and Gemini free tiers were also validated live on
> 2026-11-30; the other providers listed have not been; see [Provider support](#provider-support).

## What it does

- **A strict priority ladder across providers.** Credentials are ordered explicitly. The default route tries
  them in that order, and other strategies (round-robin, weighted, lowest latency, lowest cost, most
  reliable) are available per route.
- **Multiple keys per provider, without multiplying limits.** Keys that draw on the same provider account
  go in a quota pool, so adding a second key doesn't double a free tier on paper.
- **Atomic admission before every upstream call.** Requests, tokens, cost and concurrency limits are checked
  and reserved in one database transaction before anything is sent, on SQLite and PostgreSQL. `requests`
  and `concurrent` limits are hard guarantees, even under concurrency. Token and cost limits are enforced
  against conservative reservations: output is bounded by the `max_tokens` Keyladder sends upstream, and
  input tokens are estimated, which is not a strict upper bound for every tokenizer
  ([details](docs/quotas.md#how-exact-the-limits-are)).
- **Protected reserves.** Keep the last part of a quota for the projects or keys that are allowed to use it.
- **Paid usage is off by default.** A paid model needs the gateway switch, the credential's opt-in and a
  known price. A free request never falls back to a paid model unless the route explicitly says so.
- **Capability-aware routing.** Tools, JSON schema output, vision, streaming, context window and max output
  are checked per model. A request that needs tools is never sent to a model that doesn't support them.
- **Fallback that respects what already happened.** Rate limits, auth failures and 5xx move on to the next
  candidate. Invalid requests don't get retried elsewhere. A stream that has already sent output to the
  client is never silently replayed on another model. Read timeouts are recorded as "may have been billed".
- **Circuit breakers and cooldowns** per deployment, per credential and per pool, honouring `Retry-After`.
- **One API for your clients.** OpenAI Chat Completions (streaming, tools, JSON mode), Anthropic Messages,
  embeddings and `/v1/models`. Existing OpenAI and Anthropic SDKs work by changing the base URL.
- **A decision trace for every request.** Which candidates were considered, why each one was skipped, every
  attempt with its outcome, usage and cost. Prompts and responses are not stored.
- **A dashboard** with a routing simulator (dry-run any request against your real configuration), a
  playground, live usage against limits, deployment health and an audit log.
- **An evaluation lab.** Versioned scenarios run against a fresh throwaway gateway with scripted failures,
  and report pass/fail per check. See [Evaluation](#evaluation-and-benchmarks).
- **Secrets stay secret.** Provider keys are envelope-encrypted (AES-256-GCM) at rest. Virtual keys are
  stored as hashes and shown once. No read API, log, trace, export or error message returns a secret.

## Quick start

Requirements:

- Python 3.12+ with [uv](https://docs.astral.sh/uv/);
- Node.js 22.12+ (to build the dashboard).

Docker is the other option; see [Docker](#docker).

```bash
git clone https://github.com/sukumarmuthusamy/keyladder.git
```

```bash
cd keyladder
```

```bash
uv sync
```

```bash
cd web && npm ci && npm run build && cd ..
```

```bash
uv run keyladder serve --demo
```

The same commands work in Windows PowerShell.

`--demo` adds mock providers with fake keys, so you can try everything without a provider account; they
are clearly labelled and can be removed later. Keyladder listens on `127.0.0.1:8787` only.

On first start it prints a one-time setup link. Open it to create the owner account, then:

1. Add a provider credential (or keep the demo ones).
2. Order the ladder.
3. Create a project and a virtual key. The key is shown once.
4. Point your client at Keyladder:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="kl-...")
reply = client.chat.completions.create(
    model="auto",  # or a route name, or a concrete model such as "groq/openai/gpt-oss-120b"
    messages=[{"role": "user", "content": "Hello"}],
)
print(reply.choices[0].message.content)
```

Every response carries headers saying which provider, model and credential (by name) served it, and the
dashboard's trace page shows the full decision.

### Adding real keys

Add them in the dashboard, or set environment variables before starting:

```
KEYLADDER_CREDENTIAL__GROQ__PERSONAL=gsk_...
KEYLADDER_CREDENTIAL__GEMINI__WORK=AIza...
```

Each one becomes a credential named `<provider>/<name>`, with paid usage disallowed. A `.env` file in the
working directory is read too; `.env.example` lists every setting. See
[docs/configuration.md](docs/configuration.md).

To confirm your keys work without spending anything, run `keyladder live-check`. It checks each key and
compares the provider's model list with the catalog, without sending a single completion. Its opt-in
`--probe` mode can mark capabilities as verified on free models. It shows you the plan first and is capped
to a handful of tiny calls. See [docs/live-validation.md](docs/live-validation.md).

## Screenshots

These are taken from the running dashboard in demo mode by the end-to-end test suite.

| | |
|---|---|
| ![Overview](docs/images/overview-light.png) | ![Routing simulator](docs/images/simulator-light.png) |
| Overview: what needs attention and the next quota resets | Simulator: dry-run a request against your real configuration |
| ![Trace detail](docs/images/trace-detail-dark.png) | ![Limits](docs/images/limits-dark.png) |
| Trace: every candidate, why it was skipped, every attempt | Limits: usage against caps, with protected reserves |

## How routing works

For each request Keyladder:

1. applies hard security constraints (key and project permissions, the kill switch, the paid switch);
2. resolves the requested `model` to a route or a pinned model;
3. expands it into (credential, model) candidates in ladder order;
4. filters out candidates that lack a needed capability, are too small, are paid when paid isn't allowed,
   are cooling down, or have no room left in a limit, recording a reason for each;
5. ranks the rest by the route's strategy;
6. tries them in order, reserving quota atomically before each attempt, until one succeeds or the policy
   says stop.

Clients can narrow a request (pin a provider, forbid fallback, require free-only, lower the attempt cap)
but can never widen what their key allows. Details: [docs/routing.md](docs/routing.md) and
[docs/quotas.md](docs/quotas.md).

## Provider support

Built-in profiles:

- OpenAI, Anthropic (native Messages API), Google Gemini, OpenRouter, NVIDIA, Groq, Cerebras, Mistral,
  DeepSeek, Together, Cohere, Hugging Face, SambaNova and Cloudflare Workers AI;
- Ollama (local);
- any OpenAI-compatible endpoint you configure;
- third-party adapters through a plugin entry point (`keyladder.providers`).

The bundled model catalog marks every capability as *documented* (taken from provider docs), *verified*
(tested against the real API), *inferred*, *unknown* or *unsupported*. *Verified* appears only where a
`keyladder live-check` probe confirmed it during the live validation of 2026-11-30 (Groq, NVIDIA,
OpenRouter `:free`, Cloudflare and Gemini free tiers); everything else is at most *documented*. See
[docs/live-validation-results.md](docs/live-validation-results.md) for what was validated live, what
failed and the bugs it found. Catalog prices are left empty rather than guessed, so paid routing stays off
until you enter prices you trust. Free-tier limits change often; check them against your provider's current docs.
See [docs/providers.md](docs/providers.md) and [docs/compatibility.md](docs/compatibility.md).

## Evaluation and benchmarks

`keyladder eval run` runs the bundled scenarios. They cover protocol, capability, reliability, policy,
spending, security, agent and operations cases. Each one runs against a fresh, isolated gateway with
scripted upstream failures, and checks:

- the route taken;
- the response or typed error;
- the ledger;
- the trace;
- that no secret leaked anywhere.

`keyladder bench` compares three setups against the same scripted failures:

- calling a provider directly;
- a naive "try the next provider on any error" client;
- Keyladder.

It counts correct outcomes, eligibility mistakes, unsafe retries, budget violations and added latency.

Both are synthetic: they measure routing and safety behaviour against a stub, not real-provider latency or
model quality. The recorded results, the method and the caveats are in
[docs/evaluation.md](docs/evaluation.md) and [docs/benchmarks.md](docs/benchmarks.md).

## Docker

```bash
docker compose up -d
```

```bash
docker compose logs gateway
```

The second command shows the setup link.

The compose file publishes the gateway on `127.0.0.1:8787` only, keeps data in a named volume, and has
optional `postgres` and `mock` profiles. [docs/deployment.md](docs/deployment.md) covers PostgreSQL,
backups, upgrades and what to do before exposing Keyladder beyond your own machine (in short: put TLS in
front of it and read the threat model first).

## Security

- **Owner sign-in:** first-run setup token, Argon2id password hashing, HttpOnly SameSite=Strict session
  cookies, per-session CSRF tokens, exact Origin checks and login throttling.
- **Provider keys:** encrypted with a per-secret data key wrapped by a master key, which can be rotated.
- **Virtual keys:** stored as hashes and scoped to a project.
- **Custom provider URLs:** checked against private, loopback and metadata addresses at configuration time
  and again when connecting.
- **Backups:** HMAC-authenticated; secrets inside stay encrypted.

The design and its known limits are in [docs/security/threat-model.md](docs/security/threat-model.md).
To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Documentation

- [Architecture](docs/architecture.md) and the [decision records](docs/adr/)
- [Configuration](docs/configuration.md) · [Deployment](docs/deployment.md)
- [Routing](docs/routing.md) · [Quotas and limits](docs/quotas.md) · [Data model](docs/data-model.md)
- [API](docs/api.md) · [Compatibility](docs/compatibility.md) · [Providers](docs/providers.md)
- [Evaluation](docs/evaluation.md) · [Benchmarks](docs/benchmarks.md) · [Live validation](docs/live-validation.md) · [Live results (2026-11-30)](docs/live-validation-results.md)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). The short version: no real provider keys in tests, no paid calls
in CI, and a failing test first for anything security-related.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
