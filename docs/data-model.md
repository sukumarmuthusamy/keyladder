# Data model

The schema is defined in `src/keyladder/db/models.py` and created by Alembic migrations in
`src/keyladder/db/migrations/versions/` (currently `0001_initial_schema`). The same schema runs on SQLite
(default) and PostgreSQL; a test checks that the migration and the models never drift apart.

## Conventions

- **Ids** are ULIDs (26-character Crockford base32, sortable by time). Request ids are `req_<ULID>`.
- **Timestamps** are timezone-aware UTC (`UTCDateTime`). SQLite stores them as naive UTC text, so sorting
  them as strings gives chronological order. PostgreSQL stores `timestamptz`. Binding a naive datetime raises
  an error.
- **JSON** columns use `JSON` (JSONB on PostgreSQL). Python `None` becomes SQL `NULL`, so a column
  documented as "null = all" really means NULL.
- **`model_id`**: every `model_id` column refers to `models.id` (the internal row id), **except**
  `models.model_id`, which is the provider's upstream model identifier.
- **History outlives configuration.** The ledger (`usage_entries`) and traces (`requests`,
  `request_attempts`) store project/key/credential/model ids *without* foreign keys. Deleting a credential
  therefore never rewrites or deletes usage history.
- **Constraint names** follow a fixed convention (`pk_`, `uq_`, `ix_`, `fk_`, `ck_<table>_<name>`) so future
  migrations can target them.
- **Money** is integer micro-USD. Token counts and counters are `BIGINT`.

## Tables

### Owner and access

| Table | Purpose | Notable columns / constraints |
|---|---|---|
| `owners` | The single owner account (v1 has no multi-user). | `username` unique; `password_hash` is Argon2id; `password_changed_at`, `last_login_at` |
| `sessions` | Dashboard sessions. | `token_digest` (SHA-256 of the opaque cookie token) unique; `csrf_token_digest`; `expires_at` (absolute limit); `last_seen_at` (idle limit); `revoked_at`; `user_agent_hash`, `source_ip_hash` (keyed hashes) |
| `setup_tokens` | One-time tokens for first-run setup (`initial`) and `keyladder reset-owner` (`reset`). | `token_digest` unique; `expires_at`, `used_at`, `invalidated_at`. Issuing a token invalidates every unused one |
| `master_key_state` | Single row (`id = 1`, enforced by a CHECK). | `kek_id` of the current master key, plus an encrypted canary used to check the loaded key at startup |
| `audit_events` | One row for every control-plane change and every security event. | `actor` (`owner:<name>`, `cli`, `system`, `anonymous`), `action` (for example `credential.rotate_secret`), `resource_type/id`, `request_id`, `source_ip_hash`, `details` (never secret; the writer rejects keys such as `secret`, `token` and `password`) |

### Configuration

| Table | Purpose | Notable columns / constraints |
|---|---|---|
| `projects` | Tenant boundary for virtual keys. | `slug` unique; `default_route`; `allowed_routes` (NULL = all); `may_use_reserve`; `enabled` |
| `provider_configs` | Owner overrides of catalog provider profiles, plus custom OpenAI-compatible endpoints. | `provider_slug` unique; `is_custom`; `base_url` (custom only; validated: https unless `is_local`, private addresses need `is_local`); `is_local`; `settings` JSON |
| `quota_pools` | Groups credentials that share one provider-side account, so adding keys does not multiply limits. | `name` unique; `provider_slug` |
| `credentials` | Provider secrets (many per provider). | unique `(provider_slug, name)`; `priority` (lower is tried first); `pool_id` FK (SET NULL); `allowed_project_ids` (NULL = all); `paid_allowed` (default false); `max_concurrency` (> 0); health and validation fields; envelope-encryption fields `secret_ciphertext`, `secret_nonce`, `wrapped_dek`, `dek_nonce`, `kek_id`, `secret_version` (≥ 1); `secret_fingerprint` (12 hex chars of a keyed HMAC); `secret_hint` (last 4 characters, empty for secrets shorter than 16) |
| `models` | Model registry. | unique `(provider_slug, model_id)`; `capabilities` `{name: {state, source, checked_at}}`, where state is one of verified, documented, inferred, unknown or unsupported; `pricing` `{input_micro_usd_per_mtok, output_micro_usd_per_mtok, source, checked_at}`; `free_tier` (true, false or null); `lifecycle` (CHECK: active, deprecated, retired); `origin` (CHECK: catalog, discovered, manual); `quality_tier`; `overrides` |
| `credential_models` | Which models a credential serves, and their order. | PK `(credential_id, model_id)`, both FKs cascade; `rank` ascending; `enabled` |
| `routes` | The aliases clients send as `model`. | `name` unique; `current_version_id` (application-enforced pointer to `route_versions.id`; no FK because the two tables reference each other); `enabled`; `draft_config` (NULL = no draft), `draft_comment`, `draft_updated_at`, `draft_base_version`: an unpublished draft, never routed (ADR 0010; volatile columns, they do not bump `config_state`) |
| `route_versions` | Immutable route configurations. | unique `(route_id, version)`; `config` JSON, validated by the routing package's `parse_route_config`; `comment` |
| `route_counters` | Persisted round-robin counter. | PK `route_id` (FK cascade); `counter` BIGINT |
| `virtual_keys` | Gateway API keys (`kl-<public id>-<secret>`). | `public_id` unique; `token_digest` unique (SHA-256 of the full token); `previous_token_digest` + `previous_valid_until` (rotation grace period); `project_id` FK cascade; `allowed_routes`, `allowed_models` (NULL = no extra restriction); `allowed_endpoints` (`chat`, `messages`, `embeddings`, `models`; NULL = all); `max_cost_micro_usd` (per-request cost ceiling; NULL = none); `may_use_reserve`; `expires_at`, `revoked_at`, `rotated_at`, `last_used_at` |
| `limits` | `{scope, metric, window, cap, reserve}`. | `name` unique (the key that `apply` matches on); CHECK constraints: `cap >= 0`, `0 <= reserve <= cap`, and allowed values for `scope_type`, `metric`, `window_kind` and `source`; `timezone` (IANA); `reset_offset_minutes`; index `(scope_type, scope_id)` |
| `app_settings` | Operational settings (see `docs/configuration.md`). | `key` PK, `value` JSON. Missing keys are seeded with their defaults on startup |
| `config_state` | Single row (`id = 1`): the routing-configuration version. | `version` BIGINT, bumped in the same transaction as every routing-relevant write (see "Routing-config cache" below); not included in backups |

**Model overrides.** Catalog sync owns the descriptive columns (`display_name`, `context_window`,
`max_output_tokens`, `capabilities`, `pricing`, `free_tier`, `lifecycle`). Owner edits go into
`models.overrides`, keyed by field name, and take precedence when the effective view is built. Capability
overrides are merged per capability. `enabled` and `quality_tier` are columns that only the owner sets.
Routing should call `keyladder.services.models.effective_model(row)`.

**Limit scope ids.**

| `scope_type` | `scope_id` holds |
|---|---|
| `gateway` | NULL |
| `project` | `projects.id` |
| `key` | `virtual_keys.id` |
| `provider` | the provider slug |
| `credential` | `credentials.id` |
| `pool` | `quota_pools.id` |
| `model` | `models.id` |

**Valid window and metric combinations.** These rules are enforced by `services/limits.py`:

- `concurrent` metrics require `window_kind = none`.
- `rolling` windows need `window_seconds` between 1 and 400 days, and no offset.
- Calendar windows have no `window_seconds`. Their offset bounds are:
  - `minute`: 0
  - `hour`: 0–59
  - `day`: 0–1439
  - `month`: 0–40319, which allows resets on day 1–28 at any time of day

### Ledger and traces

| Table | Purpose | Notable columns / constraints |
|---|---|---|
| `usage_entries` | **The ledger.** One row per upstream attempt (`kind = attempt`) or manual adjustment (`kind = adjustment`). | `state` (CHECK: reserved, settled, released, uncertain); every scope dimension (`project_id`, `key_id`, `provider_slug`, `credential_id`, `pool_id`, `model_id`); `uses_reserve`; `reserved_*` and `settled_*` amounts (requests, input_tokens, output_tokens, cost_micro); `usage_confidence` (observed, estimated or unknown); `lease_expires_at`, `dispatched_at`, `finished_at`. Indexes: `(<scope>, created_at)` for each scope column, `(created_at)`, `(state, lease_expires_at)`, `(request_id)` |
| `requests` | Trace header for each client request. | `id` = server request id; `client_request_id` (a safe client-supplied `x-request-id`, which may repeat); routing `requirements` and `decision` JSON; final status, provider, model, credential, timings (`total_ms`, `first_byte_ms`, `upstream_ms` = time in upstream calls, `overhead_ms` = gateway time), tokens, cost; `retention_until`. Indexes on `created_at` and on `(project, status, provider, model) × created_at` |
| `request_attempts` | One row per upstream attempt within a request. | unique `(request_id, ordinal)`; FK cascade to `requests`; `outcome`, `error_class`, `http_status`, `latency_ms` (upstream time), `overhead_ms` (gateway time before dispatch), `retry_after_s`, `committed_stream`, tokens |
| `trace_contents` | Opt-in captured content (`content_capture`, off by default): scrubbed request messages and response text of one trace. | PK and FK `request_id` → `requests` (cascade); `expires_at` (indexed; default created + 24 h, purged by the reconciler); `request_messages` JSON, `response_text`, `truncated`. Never backed up or exported. |
| `deployment_health` | Circuit-breaker and health state per (credential, model). | unique `(provider_slug, credential_id, model_id)`; `state` (CHECK: closed, open, half_open); counters; `ewma_latency_ms`; `provider_ratelimit` JSON |
| `eval_runs` | Evaluation lab runs. | `status`, `suite_version`, `config`, `summary` and `report` JSON |

**Effective usage.** For a limit in its current window, effective usage is:

    Σ settled_* over rows in state settled
    + Σ reserved_* over rows in state reserved or uncertain

Released rows count nothing. A `concurrent` limit counts the `reserved` rows that have not finished,
regardless of window. `keyladder.quota.usage.limit_status()` implements this read side. Only
`keyladder.quota` writes ledger rows: admission, settlement, release, lease renewal and expiry (called by
the reconciler) and the owner's resolve (called by the admin API). A test enforces this.

## Routing-config cache

The data plane caches the configuration part of the routing snapshot in each process, keyed by
`config_state.version` (`services/snapshot.py: SnapshotCache`). The configuration part covers providers,
credentials (including ciphertext, priority, enabled, quarantine and cooldown), pools, models, credential
model assignments, routes and settings.

Every request reads that one row in the same read transaction as key authentication, and rebuilds the
configuration only when the version changed. Because the version lives in the database, a change made by
any process or worker is seen on the next request everywhere.

What is read fresh on every request, and never cached:

* the virtual key and its project (one joined query);
* `deployment_health`, which holds circuit, cooldown, probe, latency and counters;
* round-robin counters, read only when a round-robin route exists;
* limits and usage, which admission reads inside its write transaction.

The version is bumped automatically by SQLAlchemy session events (`db/config_version.py`):

* a flush that inserts or deletes a row of a routing table, or changes a non-volatile column of one;
* an ORM bulk `update`/`delete`/`insert` on a routing table.

Columns that never affect routing, such as `last_used_at` or validation results, are volatile. Writes
that bypass the session bump explicitly: backup restore and applied migrations.
`tests/integration/test_config_version.py` fails when a table is not classified or a routing write does
not bump the version.

## Transactions

`keyladder.db.tx.write_tx(session)` opens a transaction that holds the write lock from the start:

- **SQLite:** it emits `BEGIN IMMEDIATE`. SQLAlchemy emits every `BEGIN` itself (the sqlite3 driver's
  legacy transaction control is disabled), and the `keyladder_write_lock` execution option selects
  `IMMEDIATE`.
- **PostgreSQL:** it begins an ordinary transaction. Callers then lock rows with `for_update()` or
  `lock_rows_for_update()`, in ascending id order.

Other SQLite pragmas set on every connection: `journal_mode=WAL`, `foreign_keys=ON`,
`busy_timeout=10000`, `synchronous=NORMAL`. The tests `test_begin_immediate_serializes_writers` and
`test_second_writer_waits_for_first` prove that writers serialize, and
`test_without_write_tx_updates_are_lost_or_fail` is the negative control.

## Migrations

When `KEYLADDER_AUTO_MIGRATE=true` (the default), startup runs `upgrade head`. `keyladder migrate` does the
same explicitly. Running the bare `alembic` CLI is intentionally unsupported: migrations always run on a
connection handed in by `keyladder.db.migrate`. SQLite migrations use batch mode, so later `ALTER`s work.

## Backups

A backup is a logical, dialect-independent archive: an **encrypted envelope** (format v3, file extension
`.klbak`) around a zip.

**Envelope.**

| Part | Content |
|---|---|
| magic | `KEYLADDER-BACKUP` followed by a NUL byte (17 bytes; a zip starts with `PK`, so an old archive is recognised) |
| header length | 4 bytes, big-endian |
| header | JSON, not secret: `format`, `format_version` (3), `cipher` (`AES-256-GCM`), `kdf` (`HKDF-SHA256`), `kdf_info`, a random 32-byte `salt`, a random 7-byte `nonce_prefix`, `segment_size` (65,536) and the `kek_id` of the master key |
| segments | the zip, in 64 KiB pieces, each sealed with AES-256-GCM; the last one may be shorter |

- The key is `HKDF-SHA256(master key, salt = the header's salt, info = "keyladder:backup-archive-encryption")`.
  Each archive therefore has its own key, independent of every other key derived from the master key.
- The nonce of segment *i* is `nonce_prefix ‖ i (4 bytes, big-endian) ‖ last-flag (1 byte)`. This is the
  STREAM construction: a reordered, dropped, truncated or appended segment fails authentication.
- The whole header (magic, length, JSON) is the associated data of every segment, so changing any header
  field also fails authentication.
- With a different master key the first segment fails, and the error names both key ids.

**Inside the envelope**, the zip is the format the earlier version wrote, so the existing integrity
checks still apply:

- `manifest.json`: `format_version` 3, schema revision, kek id, per-table row counts, SHA-256 hashes and
  column kinds, plus a `mac` field. The MAC is HMAC-SHA256 over the canonical manifest, keyed by
  `master.derive("backup-mac")`.
- `tables/<name>.jsonl`: one JSON object per row.

Tables that are never backed up: `alembic_version` (the revision is in the manifest), `config_state`
(runtime cache state; restore bumps it) and `trace_contents` (opt-in captured content, which has its own
short expiry).

**Writing.** All tables are read in one read transaction. Secrets stay encrypted (per secret, and again by
the envelope), and the master key is never included. The plaintext zip is built in memory, spilling to an
anonymous 0600 temporary file in the backup's own (0700) directory when it is larger than 64 MiB; only
the envelope is written to the destination, which is created 0600 and never overwritten.

**Retention.** `keyladder backup --keep N` deletes all but the newest N files named
`keyladder-backup-<YYYYmmddTHHMMSSZ>.klbak` (or the format v2 `.zip`) in the directory of the new backup,
ordered by the timestamp in the name. `pre-rotation-*` and `pre-restore-*` safety copies and files with
other names are never deleted.

**Restoring.** Restore refuses anything it cannot trust before writing:

- It decrypts and authenticates the envelope, then authenticates the manifest, so a modified archive or
  one sealed with a different key is refused.
- It checks the table checksums, and checks that the configured master key decrypts the canary and every
  credential.
- It refuses a backup with more than one owner row.

It then revokes every restored session and invalidates unused setup tokens. In **one transaction on one
connection**, it drops the existing schema, migrates to the backup's revision, inserts all rows and upgrades
to head. A failure therefore leaves the original database untouched. `--force` writes a pre-restore backup
first.

**Older archives.** Format v2 archives (a plain zip whose manifest is HMAC-authenticated, written before
the envelope existed) still restore. The CLI prints a warning, because their table data (traces, audit
metadata, configuration) is readable by anyone who has the file; make a new backup afterwards. Archives
older than v2 are not authenticated and are refused.

Because the format is logical, a SQLite backup can be restored into PostgreSQL (and the other way round);
this is covered by `test_postgres_round_trip`.
