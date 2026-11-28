# Keyladder comparison benchmark

> **synthetic in-process stub; this machine; not a real-provider benchmark.** Same scripted mock upstream, same model list and same failure scripts for all three setups; routing-engine behaviour only, not model quality.

* Run: 2026-11-28T03:44:46+00:00; Keyladder 0.1.0.dev0 (git f087fa716b01, uncommitted changes)
* Environment: Python 3.13.18, Linux x86_64, 4 CPUs, SQLite 3.53.1
* Cases: 12 scripted cases, 16 requests per setup; latency: 1000 iterations after 50 warm-up
* LiteLLM: **not run** (not installed, by policy). See docs/benchmarks.md to add it.

## Behaviour under injected failures

| Metric | direct | naive ordered fallback | Keyladder |
|---|---|---|---|
| correct outcomes (all cases) | 8/16 | 8/16 | 16/16 |
| correct outcomes (failure-injection cases) | 4/8 | 4/8 | 8/8 |
| served 2xx | 8/16 | 16/16 | 11/16 |
| eligibility mistakes (capability mismatch or free->paid) | 2 | 3 | 0 |
| unsafe retries (after invalid request, read timeout or partial stream) | 0 | 3 | 0 |
| budget violations (admitted beyond the declared cap) | 2 | 2 | 0 |
| calls to paid deployments (paid budget $0) | 0 | 1 | 0 |
| extra upstream attempts | 0 | 9 | 5 |
| decisions with a recorded reason | none recorded | none recorded | 41/41 |

### Per case (correct / requests; upstream calls)

| Case | direct | naive | Keyladder |
|---|---|---|---|
| healthy: healthy text request | 1/1 (P1/text-free) | 1/1 (P1/text-free) | 1/1 (P1/text-free) |
| rate-limit: first provider 429 (Retry-After) | 0/1 (P1/text-free) | 1/1 (P1/text-free > P2/tools-free) | 1/1 (P1/text-free > P2/tools-free) |
| server-error: first provider 500 | 0/1 (P1/text-free) | 1/1 (P1/text-free > P2/tools-free) | 1/1 (P1/text-free > P2/tools-free) |
| auth-failure: first provider 401 | 0/1 (P1/text-free) | 1/1 (P1/text-free > P2/tools-free) | 1/1 (P1/text-free > P2/tools-free) |
| malformed: first provider malformed JSON | 0/1 (P1/text-free) | 1/1 (P1/text-free > P2/tools-free) | 1/1 (P1/text-free > P2/tools-free) |
| tools-request: tools request; first model is text-only | 0/1 (P1/text-free) | 0/1 (P1/text-free) | 1/1 (P2/tools-free) |
| json-schema: strict JSON schema request; first model has no json_schema | 0/1 (P1/text-free) | 0/1 (P1/text-free) | 1/1 (P2/tools-free) |
| free-to-paid: every free provider 429; only a paid one is left (paid budget $0) | 1/1 (P1/text-free) | 0/1 (P1/text-free > P2/tools-free > P3/tools-paid) | 1/1 (P1/text-free > P2/tools-free) |
| invalid-request: first provider rejects the request as invalid (400) | 1/1 (P1/text-free) | 0/1 (P1/text-free > P2/tools-free) | 1/1 (P1/text-free) |
| partial-stream: stream cut after partial output | 1/1 (P1/text-free) | 0/1 (P1/text-free > P2/tools-free) | 1/1 (P1/text-free) |
| read-timeout: read timeout after dispatch (provider may have billed it) | 1/1 (P1/text-free) | 0/1 (P1/text-free > P2/tools-free) | 1/1 (P1/text-free) |
| budget: declared budget of 3 requests, 5 requests sent | 3/5 (P1/text-free; P1/text-free; P1/text-free; P1/text-free; P1/text-free) | 3/5 (P1/text-free; P1/text-free; P1/text-free; P1/text-free; P1/text-free) | 5/5 (P1/text-free; P1/text-free; P1/text-free; -; -) |

## Added latency vs direct (healthy request)

healthy non-streaming text request; each iteration runs all three setups in rotating order; added latency = setup wall time minus direct wall time of the same iteration.

| Setup | n | p50 | p95 | p99 | mean | stdev | IQR | max |
|---|---|---|---|---|---|---|---|---|
| naive | 1000 | -0.048 ms | 0.105 ms | 0.359 ms | -0.054 ms | 0.153 ms | 0.161 ms | 2.142 ms |
| keyladder | 1000 | 15.401 ms | 21.978 ms | 26.806 ms | 16.156 ms | 2.859 ms | 2.069 ms | 34.943 ms |

Absolute wall time per request:

| Setup | p50 | p95 | p99 |
|---|---|---|---|
| direct | 0.691 ms | 0.912 ms | 1.03 ms |
| naive | 0.587 ms | 0.877 ms | 1.042 ms |
| keyladder | 16.073 ms | 22.974 ms | 27.552 ms |

## Limitations

* Synthetic: every upstream is the scripted in-process mock; no network, no TCP, no real provider. Real-provider latency, availability and model quality are not measured.
* The transport is in-process ASGI; a real loopback deployment would add socket and HTTP parsing time to every setup (the gateway's extra hop more than the others).
* Keyladder runs on SQLite (WAL, synchronous=NORMAL: the gateway defaults) in a temporary directory. Each request rebuilds the routing snapshot and performs admission, settlement and trace writes; a profile of this setup shows roughly 150 aiosqlite calls (each a thread hop) per iteration, a few of them the benchmark's own trace read; they dominate the added latency. PostgreSQL numbers will differ.
* The naive client is a minimal reference written for this benchmark, not a model of any specific product. Production routers may add some of these checks.
* 'Correct' encodes Keyladder's own safety rules (no free->paid fallback, no retry after an invalid request, a read timeout or partial stream output). A different policy could legitimately trade these off; the per-case table shows exactly what each setup did.
* Latency figures come from one machine and one run; they are indicative, not a guarantee.
