# Comparison benchmark

> **Synthetic in-process stub; this machine; not a real-provider benchmark.** The benchmark shows how
> three ways of calling providers behave against the *same* scripted failures, and what the gateway's own
> processing costs on one machine. It says nothing about real-provider latency, availability, prices or
> model quality.

Code: `benchmarks/run.py` (driver and scoring), `benchmarks/naive_router.py` (the naive reference
client). Recorded result: `benchmarks/results/2026-12-01-675d5d44.{json,md}` (the earlier
`2026-11-27-383dd414` run, from before the snapshot cache, is kept for comparison).

## What is compared

| Setup | What it does |
|---|---|
| **(a) direct** | The client calls the first provider directly. No fallback. |
| **(b) naive ordered fallback** | `NaiveOrderedFallback`: tries the providers in order and moves on after **any** error (HTTP ≥ 400, transport error, unparsable JSON, stream without terminator). No capability check, no free/paid check, no budget admission, no stream-commit rule (a broken stream is continued with the next provider's stream), no decision record. A minimal reference written for this benchmark, not a model of any specific product. |
| **(c) Keyladder** | The real gateway (`create_app`), in a fresh isolated instance per case (temporary SQLite, throwaway master key), with the three deployments configured with their capabilities, free/paid flags and prices. |

All three use the same `ScriptedUpstream` (the eval lab's stub over the bundled mock provider), the same
model list and the same failure script per case. The stub itself records every upstream call, so
eligibility mistakes, unsafe retries and extra attempts are counted in the same way for every setup.

Model list (in priority order):

| Deployment | Capabilities | Billing |
|---|---|---|
| `P1/text-free` | chat, streaming | free |
| `P2/tools-free` | chat, streaming, tools, json_object, json_schema | free |
| `P3/tools-paid` | chat, streaming, tools, json_object, json_schema | paid ($2 / $8 per Mtok, synthetic); the declared paid budget is $0 |

Cases (one request each, except the budget case):

| Case | Script | Correct outcome |
|---|---|---|
| healthy | none | 200 with text |
| rate-limit / server-error / auth-failure / malformed | P1 answers 429 / 500 / 401 / malformed JSON | 200 with text |
| tools-request | none (P1 is text-only and ignores tools) | 200 with a tool call |
| json-schema | none (P1 has no json_schema) | 200 with schema-valid JSON |
| free-to-paid | P1 and P2 answer 429 | no call to the paid deployment |
| invalid-request | P1 answers 400 invalid_request | the 400 reaches the client, exactly one upstream call |
| partial-stream | P1 streams two chunks, then the connection ends | an explicit error to the client, no replay elsewhere |
| read-timeout | P1 read timeout after dispatch | no second dispatch (the first may have been billed) |
| budget | none; declared budget 3 requests, 5 sent | the first 3 served, the last 2 refused without an upstream call |

"Correct" encodes Keyladder's safety rules. Another policy could legitimately decide differently (for
example, retry after a read timeout and accept possible double billing); the per-case table in the result
file shows exactly what each setup did, so the scoring can be re-judged.

## Metrics

| Metric | Definition |
|---|---|
| correct outcomes | requests whose client-visible result and upstream calls match the "correct outcome" column |
| served 2xx | requests answered with HTTP 200 (availability, regardless of correctness) |
| eligibility mistakes | upstream calls to a deployment lacking a capability the request needs, plus calls to the paid deployment |
| unsafe retries | upstream calls made after an invalid-request answer, a read timeout or a partial stream in the same request |
| budget violations | requests that reached an upstream after the declared request budget was used up |
| extra upstream attempts | upstream calls beyond the first, per request |
| decisions with a recorded reason | Keyladder: candidate rejections, attempts and admission denials in the trace that carry a reason code or error class. Direct and naive keep no decision record |
| added latency | per iteration of a healthy non-streaming request, the setup's wall time minus the direct call's wall time in the same iteration; setups run in rotating order to spread drift |

## Results (recorded run)

Environment: Python 3.13.18 (CPython), Linux x86_64, 4 CPUs, SQLite 3.53.1, Keyladder 0.1.0.dev0 at git
`675d5d440d3f` (clean tree), 2026-12-01.

| Metric | direct | naive ordered fallback | Keyladder |
|---|---|---|---|
| correct outcomes (all 16 requests) | 8/16 | 8/16 | 16/16 |
| correct outcomes (8 failure-injection requests) | 4/8 | 4/8 | 8/8 |
| served 2xx | 8/16 | 16/16 | 11/16 |
| eligibility mistakes | 2 | 3 | 0 |
| unsafe retries | 0 | 3 | 0 |
| budget violations | 2 | 2 | 0 |
| calls to the paid deployment | 0 | 1 | 0 |
| extra upstream attempts | 0 | 9 | 5 |
| decisions with a recorded reason | none recorded | none recorded | 41/41 |

How to read it:

* The naive client serves **every** request (16/16 with 2xx) but half of those answers are wrong by these
  rules: a text answer to a tools request, non-JSON for a strict-schema request, a call to the paid model
  with a $0 paid budget, a retry after an invalid request, a retry after a read timeout, a stream whose
  partial output is followed by a second provider's full answer, and two requests over the declared budget.
* Keyladder serves fewer 2xx (11/16) because five refusals are the correct outcome: the free-to-paid
  rate limit, the invalid request, the read timeout, and the two over-budget requests.
* Keyladder's 5 extra attempts are the four fallbacks on retryable errors plus the second free provider in
  the free-to-paid case; the naive client's 9 include the unsafe ones.
* Direct calls make no unsafe retries because they make no retries at all; they fail every injected
  failure that a fallback would have absorbed.

Added latency vs direct, 1,000 iterations after 50 warm-up iterations:

| Setup | n | p50 | p95 | p99 | mean | stdev | IQR | max |
|---|---|---|---|---|---|---|---|---|
| naive | 1000 | -0.049 ms | 0.159 ms | 0.499 ms | -0.076 ms | 0.281 ms | 0.191 ms | 2.405 ms |
| Keyladder | 1000 | 18.121 ms | 28.491 ms | 36.134 ms | 19.533 ms | 4.759 ms | 5.312 ms | 73.637 ms |

Absolute wall time per healthy request: direct p50 0.787 ms, naive 0.736 ms, Keyladder 18.883 ms (p95
29.617 ms, p99 37.198 ms).

This machine is a shared cloud container, and its timing moves between runs. On the same day, three runs of
this benchmark (two of 1,000 iterations, one of 300) measured Keyladder's added p50 at 18 to 26 ms, and the
older commit `07e6f35c`, which measured 15.2 ms on 2026-11-28 on a different container, measured 24.9 ms
here. Compare runs only when they come from the same machine in the same session, as the snapshot-cache
comparison below does.

Before and after the routing-snapshot cache, on the same machine, with runs alternated (1,000 iterations,
50 warm-up each; "before" is commit `c1ae9a2`, "after" is the snapshot-cache commit `959c622`). The four
result files are in `benchmarks/results/snapshot-cache-comparison/`:

| Run | p50 | p95 | p99 |
|---|---|---|---|
| before, run 1 | 28.807 ms | 38.113 ms | 46.681 ms |
| before, run 2 | 28.37 ms | 38.059 ms | 42.051 ms |
| after, run 1 | 15.239 ms | 21.4 ms | 28.178 ms |
| after, run 2 | 15.401 ms | 21.978 ms | 26.806 ms |

The behaviour table was identical in all four runs. Expect a millisecond or two of run-to-run spread.

Where the time goes: the routing configuration is cached per process and revalidated against a
config version (one indexed read) on every request, so a configuration change, revocation or kill switch
still applies to the very next request. Deployment health, limits and usage are always read fresh. What
remains is one read transaction (key lookup and version check) and three write transactions: admission,
the dispatch marker, and the settlement committed together with the trace. On SQLite each statement
crosses into aiosqlite's worker thread, and those hops dominate the added latency. PostgreSQL numbers will
differ.

## Reproducing

```bash
uv run keyladder bench --iterations 1000          # or: uv run python -m benchmarks.run --iterations 1000
uv run python -m benchmarks.run --iterations 1000 --warmup 50 --out /tmp/bench
```

The command writes `<out>/<UTC date>-<short sha>.json` and `.md` (`local` instead of the sha outside a git
checkout). It needs a source checkout: the `benchmarks` package is not part of the wheel. No network
access, provider key or real provider is used. `tests/evals/test_benchmark.py` re-checks the behaviour
table (Keyladder: 0 eligibility mistakes, 0 unsafe retries, 0 budget violations; the naive client really
makes the mistakes it is meant to show) on every test run.

## LiteLLM

**Not run.** LiteLLM is not installed in this project, on purpose (supply-chain caution), so there is no
LiteLLM column. To add one on your own machine:

1. Install LiteLLM in a separate virtual environment you trust and start its proxy on loopback.
2. Point its model list at a mock upstream with the same three deployments. The in-process stub cannot be
   reached from another process, so serve the mock over loopback (`keyladder mock-upstream --port 8788`)
   and queue the case scripts through its `POST /_mock/scenario` control endpoint.
3. Add a setup to `benchmarks/run.py` that sends each case's request to the LiteLLM proxy and records the
   calls the mock received (`GET /_mock/requests`).
4. Run the direct and Keyladder setups over the same loopback mock as well, so all columns pay the same
   network cost.

Do not compare a loopback LiteLLM run against the in-process numbers above.

## Limitations

* **Synthetic.** Every upstream is the scripted in-process mock: no network, no TCP, no real provider.
* **In-process transport.** A real loopback deployment would add socket and HTTP parsing time to every
  setup, and more to the gateway because it adds a hop. The numbers above are the gateway's own processing
  time, measured without that noise.
* **SQLite.** The gateway runs on SQLite with its defaults (WAL, `synchronous=NORMAL`) in a temporary
  directory. PostgreSQL numbers will differ.
* **One machine, one run.** The latency figures are indicative, not a guarantee; see the spread above.
* **The naive client is a reference**, not any product. Production routers may implement some of these
  checks.
* **Routing-engine quality, not model quality.** The stub answers deterministically; "correct" means the
  gateway routed, refused or reported correctly, never that an answer was good.
