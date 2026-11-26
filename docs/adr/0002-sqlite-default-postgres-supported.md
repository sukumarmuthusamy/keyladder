# ADR 0002: SQLite by default, PostgreSQL supported

Status: accepted (2026-11-26)

## Context
The blueprint proposed PostgreSQL everywhere. The primary user runs a single gateway on a laptop
(often Windows). Requiring a database server makes the first run much heavier.

## Decision
- Default: SQLite in WAL mode via aiosqlite. Admission transactions start with `BEGIN IMMEDIATE`,
  which takes the database write lock up front, so concurrent admissions serialize, including across
  several processes using the same file.
- Supported: PostgreSQL (asyncpg). Admission locks the relevant `limits` rows with
  `SELECT … FOR UPDATE` in ascending id order to avoid deadlocks.
- The same Alembic migrations run on both. Concurrency tests run on both in CI.

## Consequences
- `pip install keyladder && keyladder serve` works with no external services.
- SQLite serializes all writes; that is fine at personal scale (hundreds of requests per second are
  far beyond free-tier provider limits). Teams or multi-host deployments should use PostgreSQL.
