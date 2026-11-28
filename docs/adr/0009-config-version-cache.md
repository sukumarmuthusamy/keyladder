# ADR 0009: Cache routing configuration behind a version; settle together with the trace

Status: accepted (2026-11-28)

## Context
Every request rebuilt the full routing snapshot from the database, read the kill switch, paid switch and
trace-retention settings separately, and committed settlement, the health update and the trace in three
separate write transactions. On SQLite each statement is a hop into aiosqlite's worker thread, and this
work was most of the gateway's added latency (about 28 ms p50 in the synthetic benchmark).

Caching is only acceptable if a revocation, kill switch, limit change or cooldown still applies to the very
next request, in every process that shares the database.

## Decision
- A single-row table `config_state` holds a version number. SQLAlchemy session listeners bump it in the
  same transaction as any write to a routing table, including ORM bulk statements. Columns that never
  affect routing (such as `last_used_at`) are marked volatile and do not bump it. Backup restore and
  migrations bump it explicitly.
- Each process caches the configuration part of the snapshot and checks the version with one query, in the
  same read transaction as key authentication. A changed version rebuilds the cache before routing.
- The virtual key and project, deployment health, round-robin counters, limits and usage are never cached.
- On success, the settlement and the health update are queued on the request's trace and committed in the
  same write transaction as the trace rows, still before the response is returned. If that transaction
  fails, the settlement is retried on its own, then the trace. A queued settlement is never dropped on an
  error path.
- Reserve and the dispatch marker stay separate transactions, so crash recovery is unchanged.

## Consequences
Added latency roughly halves (p50 about 28 ms to 15 ms on the same machine; see `docs/benchmarks.md`).
Between the upstream response and the trace commit, the reservation counts at its full reserved amount, so
limits err on the conservative side during that window. Every routing table must be classified as routing
or volatile; `tests/integration/test_config_version.py` fails when one is not, and checks that a second
process sees each kind of change on its next request.
