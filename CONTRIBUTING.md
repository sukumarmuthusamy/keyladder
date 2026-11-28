# Contributing to Keyladder

Thanks for helping. This guide covers how to get a working checkout, which checks must pass and a few
rules that keep the project safe.

## Ground rules

- **No real provider keys in development, tests or CI.** Every automated test runs against the scripted
  mock upstream (`src/keyladder/mock_upstream`). If a change seems to need a real provider call to test,
  it needs a better mock instead.
- **No paid API calls in automated tests.** This includes "just one cheap request".
- **Never log or return secrets.** Provider keys, virtual keys, the master key, session tokens and
  setup tokens must not appear in logs, traces, error bodies, exports or the dashboard. There are
  leak-probe tests for this; add one when you add a new surface.
- **Security-relevant changes need a test that fails without the change.**

## Setup

Requirements:

- Python 3.12 or newer, with [uv](https://docs.astral.sh/uv/);
- Node.js 22.12 or newer (for the dashboard).

```bash
uv sync
cd web && npm ci && npm run build && cd ..
uv run keyladder serve --demo
```

`--demo` seeds mock providers, so the dashboard and the `/v1` API work without any provider account.
Open the URL printed in the console and use the one-time setup token shown there.

On Windows, the same commands work in PowerShell.

## Checks

Backend:

```bash
uv run ruff check .
```

```bash
uv run ruff format --check .
```

```bash
uv run mypy src/keyladder
```

```bash
uv run pytest -q
```

PostgreSQL tests run when `KEYLADDER_TEST_PG_URL` points at a disposable database, for example
`postgresql+asyncpg://postgres:password@127.0.0.1:5432/keyladder_test`. They drop and create tables, so
never point this variable at a database you care about.

Dashboard (from `web/`):

```bash
npm run lint
```

```bash
npm run format:check
```

```bash
npm run typecheck
```

```bash
npm test
```

```bash
npm run build
```

If you change an admin or `/v1` endpoint, regenerate the schema and the dashboard types:

```bash
uv run python scripts/export_openapi.py
```

```bash
cd web && npm run gen:api
```

CI fails if `openapi.json` is out of date.

## Design changes

`docs/architecture.md` is the baseline design. Changes to routing precedence, admission and accounting,
the security model or the storage layout need an ADR in `docs/adr/`. Copy the format of the existing
ADRs.

Boundaries:

- `routing/` and `providers/` must not import `api/`, `db/` or `quota/`; a test enforces this. Routing is
  pure logic over snapshots, and adapters only see a decrypted secret and a normalized request.
- Usage-ledger writes go through the functions in `quota/` (reserve, settle, release, mark uncertain,
  adjustments, lease renewal and expiry, owner resolve). An AST test
  (`tests/test_final_review_fixes.py::test_only_quota_writes_the_usage_ledger`) fails on
  `insert/update/delete(UsageEntry)`, `UsageEntry(...)` or raw SQL writing `usage_entries` anywhere else.

## Provider profiles and model catalog

Provider facts in `src/keyladder/catalog/` (limits, capabilities, prices) change often. When you
update one:

- link the provider documentation you used;
- set the capability state honestly: `documented` if it comes from docs, `verified` only after you
  tested it against the real API.

Prices and free-tier limits must have a source and a date.

## Pull requests

- Keep pull requests focused, and describe what changed and why.
- Add or update tests and docs in the same pull request.
- Add a line to `CHANGELOG.md` under "Unreleased" for user-visible changes.
- By contributing, you agree that your contribution is licensed under the Apache License 2.0.
