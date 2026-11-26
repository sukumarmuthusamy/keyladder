# ADR 0004: One usage ledger, reservations before dispatch

Status: accepted (2026-11-26)

## Decision
Every upstream attempt creates a row in `usage_entries` *before* the HTTP request is sent. The row
reserves conservative upper bounds (1 request, estimated input tokens, max output tokens, maximum
cost). The admission transaction locks every applicable limit, sums current usage from the ledger
for each limit's window, and inserts the reservation only if every limit has room (all or nothing).
Settlement replaces estimates with observed usage. Reservations carry a lease; a reconciler
releases undispatched leases and marks dispatched-but-unfinished ones `uncertain` (still counted).

Protected reserve: a limit has `cap` and `reserve`. Traffic not entitled to the reserve is admitted
only while `used + request ≤ cap − reserve`; entitled traffic may go up to `cap`.

## Why not counters
Counter rows are faster, but rolling windows, per-limit timezones, reserve accounting and crash
reconciliation all become separate bookkeeping. The ledger is the single source of truth and the
per-limit sums are indexed queries. At personal scale this is fast enough, and it is easy to audit.

## Consequences
Limits are gateway-observed. Usage made outside Keyladder with the same provider key is invisible
unless the owner records it or the provider reports it; the dashboard says so.
