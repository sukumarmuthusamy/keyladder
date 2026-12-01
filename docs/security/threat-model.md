# Threat model

Scope: Keyladder v0.1 (one process, one owner, local-first). This document covers the control plane and
the foundations: storage, secrets, the admin API, and the CLI. Data-plane threats such as malicious
upstream responses, SSRF through adapters, and quota bypass are listed where the foundation provides the
mitigation. The data-plane implementation owns the rest and must extend this document.

Each test referenced below lives in `tests/`. Running `uv run pytest -q` exercises all of them.

## Assets

| Asset | Where it lives | Why it matters |
|---|---|---|
| Provider API keys | `credentials.secret_ciphertext`, envelope-encrypted | Direct financial and account risk at the provider |
| Master key (KEK) | `KEYLADDER_MASTER_KEY` or `data/master.key` (0600) | Decrypts every provider key |
| Virtual (gateway) keys | Shown to the client once; stored only as a SHA-256 digest | Spend and quota on the owner's behalf |
| Owner password and sessions | Argon2id hash; session tokens stored as SHA-256 digests | Full control of the gateway |
| Setup tokens | Printed on the server console; stored as digests | Whoever uses one first becomes the owner |
| Configuration (routes, limits, paid switch) | Database | Changing it can enable paid usage or widen access |
| Usage ledger, traces, audit log | Database | Billing truth, forensics |
| Backups | Zip archives | Contain everything except the master key |

## Actors

- **Local user** of the same machine. Trusted if they can read `data/`; untrusted otherwise.
- **Web page in the owner's browser.** Malicious sites can attempt CSRF, DNS rebinding, or reads of a
  loopback service.
- **Network attacker.** Only relevant when `KEYLADDER_ALLOW_REMOTE=true`.
- **Holder of a stolen virtual key.**
- **Malicious or compromised upstream provider** (error bodies, headers).
- **Attacker with a copy of the database or a backup** (stolen laptop backup, mis-shared file).
- **Careless owner** (pastes keys in the wrong place, loses the master key, enables paid usage
  accidentally).

## Trust boundaries

1. Browser → admin API (`/admin/api`): session cookie, CSRF token, Origin, Host.
2. Client → data plane (`/v1`): virtual key.
3. Process → database: plaintext never crosses this boundary for provider secrets.
4. Process → master key source (environment or file).
5. Process → upstream providers: decrypted secret, sent only to the provider's configured base URL.
6. Operator → CLI (local filesystem access implies trust).

## Threats and mitigations (STRIDE)

### Spoofing

| Threat | Mitigation | Tests |
|---|---|---|
| Someone other than the owner completes first-run setup | A one-time, 256-bit setup token is printed only to the server console. It is stored as a digest, expires (24 h by default) and is consumed by a conditional `UPDATE … WHERE used_at IS NULL`. Setup requires a same-origin `Origin` and, with remote access, https. Concurrent setups are serialised (SQLite write lock; on PostgreSQL a `FOR UPDATE` lock on the singleton `master_key_state` row), and more than one owner row is refused (review F10). | `test_setup_token_flow`, `test_wrong_token_and_password_policy`, `test_setup_token_expires`, `test_setup_requires_same_origin`, `test_f10_postgres_concurrent_setup_single_owner`, `test_f10_concurrent_setup_single_owner_sqlite` |
| Password guessing | Argon2id with RFC 9106 parameters, verified in a worker thread; password policy (at least 12 characters, not the username, not repetitive); one generic error for unknown user and wrong password, with a dummy hash spent for unknown users; exponential backoff per username and per IP (5 free attempts, then 1 s, 2 s, 4 s … capped at 15 min). Each attempt is **reserved before verification** (`LoginThrottle.begin`, atomic on the event loop), so concurrent bursts cannot slip past the check. The exponent is clamped and the counter saturates, so the delay arithmetic cannot overflow (review F1). | `test_generic_errors`, `test_throttle`, `TestPasswords`, `TestThrottle`, `TestF1Throttle::*` |
| Stolen or forged session cookie | Opaque 256-bit tokens stored as SHA-256 digests; `HttpOnly; SameSite=Strict`; `Secure` over HTTPS or when remote access is enabled; idle (60 min) and absolute (12 h) expiry; revocation; password change revokes the other sessions; owner reset revokes all sessions. **The cookie alone is not a credential:** every authenticated admin request must also carry the session's random request token (`X-CSRF-Token`). That token is stored server-side only as a digest and returned only by login/setup, never by `GET /session`, so a cookie leaked to another localhost port cannot be used (review F14). The cookie is named `keyladder_session_<port>`. | `test_idle_expiry`, `test_absolute_expiry`, `test_list_and_revoke`, `test_password_change_revokes_other_sessions`, `test_reset_owner_token`, `test_forged_cookie`, `TestF14RequestToken::*`, `test_get_requires_request_token` |
| Virtual key used against the admin API | The admin API only accepts the session cookie plus request token. A request with `Authorization`, `x-api-key` or `api-key` is rejected (401 `api_key_not_allowed`), even alongside a valid cookie. | `test_virtual_key_rejected_on_admin`, `test_info_azure_style_api_key_header_rejected` |
| Virtual key guessing or enumeration | 32-byte random secret; lookup by public id followed by a constant-time digest compare; uniform timing for unknown ids; callers must return one generic error | `TestVirtualKeyFormat`, `TestKeys::test_lifecycle` |

### Tampering

| Threat | Mitigation | Tests |
|---|---|---|
| CSRF from a malicious site | The random per-session request token is required on every admin request (missing or wrong: 401 on GET, 403 on mutations). `Origin` (or `Referer`) must equal the served origin exactly (scheme, host and port) or an explicitly trusted one; requests with neither header are rejected. SameSite=Strict adds a further layer. | `test_csrf_required`, `test_wrong_origin_rejected`, `test_missing_origin_rejected_but_referer_accepted`, `test_trusted_origin`, `TestF14RequestToken::test_csrf_token_not_derivable_from_cookie` |
| DNS rebinding (a malicious domain resolves to 127.0.0.1) | Host-header allowlist (default `localhost`, `127.0.0.1`, `[::1]`) on every request | `TestHostHeader` |
| Ciphertext swapped between rows, or rolled back to an old version | AES-GCM associated data binds `credential id, provider slug, secret version`. The DEK wrap binds `kek id, credential id, version`. | `test_aad_binds_row`, `test_tampered_ciphertext` |
| Backup modified before restore (planted owner, session, key or provider override) | Format v3 archives are an AES-256-GCM envelope (STREAM segments, header as associated data, a per-file key derived from the master key), so any change to the file fails decryption. Inside, as in format v2, an HMAC-SHA256 over the canonical manifest (which holds every table's SHA-256), keyed by an HKDF subkey of the master key, is verified before any table is parsed; v2 archives still restore (with a warning) and unauthenticated (v1) archives are refused. Restore also refuses more than one owner row, revokes every restored session and invalidates unused setup tokens (review F5). | `test_tampered_archive_rejected`, `test_envelope_detects_flipped_truncated_and_extended_files`, `TestF5BackupAuthentication::*` |
| Lost updates or races in counters, uniqueness checks or admission | `write_tx` takes the SQLite write lock up front (`BEGIN IMMEDIATE`); on PostgreSQL, `SELECT … FOR UPDATE` in ascending id order | `test_begin_immediate_serializes_writers`, `test_second_writer_waits_for_first`, `test_postgres_migration_and_for_update`, `test_lock_rows_for_update_orders_by_id` |
| A shared config document redirects a built-in provider's keys (`providers: [{slug: openai, custom: true, base_url: https://attacker…}]`) | Provider configuration has one write path, `services.providers.upsert_provider_config`, used by the admin endpoints and by import/apply. Built-in slugs can never be custom, `base_url`/`is_local` exist only on custom rows, and the custom flag never flips. A legacy custom row on a built-in slug is shown as an `anomaly`, refuses updates, is deletable, and is ignored by every consumer (`custom_base_url_for`, the credential tester, `services/snapshot.resolve_provider`) (review F2). | `TestF2ProviderShadowing::*` |
| A failed restore destroys the installation | Drop, migrate-to-revision, inserts and upgrade-to-head run in one transaction on one connection (transactional DDL on both backends). `--force` writes a pre-restore backup first; the CLI reports database errors in one line (review F6). | `TestF6AtomicRestore::*` |
| "Remove demo data" deletes owner objects with demo-like names | Demo removal deletes only the ids the seed recorded when it created them (`app_settings._demo_objects`), never by name prefix; legacy seeds are adopted only by an exact match on the pre-apply state; the audit lists the removed names (review N7). | `TestN7DemoRemoval::*` |
| Inconsistent limits (reserve above cap, bad timezone) | API validation plus database CHECK constraints | `TestLimits::test_validation`, `test_constraints_enforced` |
| Oversized or chunked request bodies | Content-Length check, and chunked bodies are buffered up to `MAX_BODY_BYTES` before the app sees them (413) | `test_body_limit_content_length` |
| Accidental paid usage | Off by default. Turning it on needs explicit confirmation **on every path**: `PATCH /settings` (`confirm_paid_usage`), config import (`confirm_paid_usage`) and `keyladder apply` (`--confirm-paid-usage`). All of them go through `app_settings.apply_settings`, which emits `settings.paid_usage` (and per-key `settings.update`) audit events. Each credential must also opt in (`paid_allowed`, default false). (review F3). | `test_paid_usage_requires_confirmation`, `TestF3PaidUsageViaImport::test_import_paid_usage_requires_confirmation` |

### Repudiation

| Threat | Mitigation | Tests |
|---|---|---|
| A change cannot be attributed | Every mutation writes an `audit_events` row with actor, action, resource, request id and a keyed IP hash. Failed logins are audited without the typed password. | `audit_actions` assertions throughout `test_admin_api.py`, `test_failed_login_audited_without_password`, `test_audit_pagination_and_filters` |

### Information disclosure

| Threat | Mitigation | Tests |
|---|---|---|
| Provider secret in API responses | Response models never include secret, ciphertext or DEK fields. Only a 12-hex keyed fingerprint and the last 4 characters (none for short secrets) are shown. Bulk import never echoes values. Validation errors never echo input. | `test_create_never_returns_secret`, `test_bulk_import`, `test_validation_errors_do_not_echo_input`, `test_owner_cannot_read_ciphertext_columns`, `test_secrets_never_leak_anywhere` |
| Provider secret in logs | Allowlist log filter (unknown `extra` fields are dropped; messages and tracebacks are scrubbed); `redact_secrets` for the `sk-`, `sk-ant-`, `sk-or-`, `AIza`, `gsk_`, `nvapi-`, `hf_`, `xai-`, `kl-`, `Bearer`/`Basic` and `key=` shapes; access log records the path without the query string; uvicorn access log disabled | `test_log_filter_allowlists_fields_and_scrubs`, `TestRedaction`, `test_secrets_never_leak_anywhere`, `TestEnvImport::test_idempotent_and_conflict` |
| Upstream error text carries a key (for example "invalid key sk-…") | `redact_for_storage()` also scrubs the exact secret used, and truncates the text. It is applied to tester output before storage. The data plane must use it for all upstream text. | `test_tester_default_and_injected`, `test_exact_secret_and_truncation` |
| Database file or backup stolen | Provider secrets are envelope-encrypted; the master key is stored separately and is never in backups. Backup files (format v3) are encrypted as a whole, so traces, audit metadata and configuration in a stolen backup are unreadable without the master key; older v2 backups are not, so replace them. Password, session, setup-token and virtual-key values are stored only as hashes. | `test_secrets_never_leak_anywhere` (scans `keyladder.db*`), `TestBackup::test_round_trip` (no table data readable in the file), eval `operations.backup-restore` |
| Prompts and responses stored by content capture (personal data, pasted keys) | Off by default; turning it on is an explicit, confirmed, audited setting with a warning in the dashboard. Content goes to a separate `trace_contents` table, never into the trace decision, exports, backups or the config export. Before storage, every stored provider credential secret (and its JSON-escaped, base64 and percent-encoded forms), the caller's virtual key and the known key shapes of `redact_secrets` are replaced with `[REDACTED]`, then each part is capped at 64,000 characters. Short retention (24 h by default, at most 168 h) enforced by the reconciler, cascade-deleted with the trace, and a "Purge captured content now" action (`POST /admin/api/content/purge`, audited). Embeddings are never captured. | `tests/integration/test_content_capture.py` (`test_capture_stores_scrubbed_messages_and_response`, `test_capture_streaming_response_is_scrubbed`, `test_capture_anthropic_messages_includes_system`, `test_capture_retention_purges_content_but_keeps_the_trace`, `test_default_retention_is_24_hours`, `test_purge_now_deletes_all_content_and_is_audited`, `test_captured_content_is_never_backed_up`) |
| Trace or audit export leaks content or secrets | `GET /admin/api/traces/export` and `/audit/export` (JSON Lines, owner session only, audited as `trace.export` / `audit.export`) serialize the metadata response models only: never captured content; error text in traces is already scrubbed and audit details are checked for secret-like keys. | `test_trace_export_is_jsonl_metadata_filtered_by_time`, `test_capture_stores_scrubbed_messages_and_response` (export has no content), `test_exports_require_the_owner_session` |
| Capability probes from the dashboard spend money or leak text | `POST /admin/api/models/{id}/probe` reuses the CLI's plan, caps and paid rule (a paid target needs `allow_paid`, `paid_usage_enabled` and the credential's `paid_allowed`); `dry_run` returns the plan with no inference; running needs `consent: true`; one run at a time; audited as `model.probe`; results carry only lengths, finish reasons and error classes. | `tests/integration/test_model_probe.py` |
| Stack traces or internals in errors | Central exception handlers plus an innermost error-boundary middleware: generic 500 envelopes carrying a request id; `/health/ready` reports no internals | `test_unhandled_errors_have_no_stack_trace`, `TestHealth` |
| Cross-origin reads, clickjacking | No CORS on any route; CSP `default-src 'self'; frame-ancestors 'none'`; `X-Frame-Options: DENY`; `nosniff`; `Referrer-Policy: no-referrer` (keeps the `/setup?token=` URL out of referrers); `Cache-Control: no-store` on API responses (plaintext virtual keys are never cached) `/index.html` gets the same nonce CSP and `no-store` as the SPA fallback (review I2). `/openapi.json` is served only to the signed-in owner, and there is no `/docs`/`/redoc` (review I3). | `test_security_headers`, `test_no_cors_on_admin`, `TestKeys::test_lifecycle`, `TestI2IndexHtml::*`, `TestI3OpenApi::*` |
| Path traversal through the SPA static handler | Paths are resolved and must stay under the static root; API prefixes never fall back to the SPA | `test_history_fallback_and_assets` |
| Local users read the database (owner hash, traces, audit) | On POSIX, the data and backup directories are created 0700 and the SQLite file is pre-created 0600 (SQLite gives `-wal`/`-shm` the same mode); existing files are tightened, and an existing data dir that is open to others is logged. On Windows, POSIX modes do not apply: keep `KEYLADDER_DATA_DIR` inside your user profile (for example `%LOCALAPPDATA%\\keyladder`), or restrict it with `icacls <dir> /inheritance:r /grant:r %USERNAME%:F` (review F8). | `test_f8_data_dir_and_db_private` |
| Remote sign-in over plain http (setup token, password and cookie in clear text) | With `ALLOW_REMOTE`, setup/login from a non-loopback client over http returns 400 `tls_required` before the setup token is consumed. `KEYLADDER_TRUSTED_PROXIES` makes uvicorn honour `X-Forwarded-Proto/For` from a TLS-terminating proxy. `KEYLADDER_INSECURE_HTTP=true` is an explicit, loudly warned opt-out (the cookie is then not `Secure`) (review F11). | `TestF11RemotePlainHttp::*` |
| Container-local access trusts too much (Docker: browser traffic arrives from the bridge gateway) | `KEYLADDER_CONTAINER_LOCAL` (the default gateway as a /32) / `KEYLADDER_LOCAL_PEERS`. Off by default; private ranges only, at most IPv4 /24 or IPv6 /120 (`0.0.0.0/0`, public, link-local and documentation ranges refused). The setting affects **only** the TLS-required check and the cookie `Secure` flag. It cannot be combined with `TRUSTED_PROXIES`, so `X-Forwarded-For` can never make a client local. The default route must have destination 0 **and** mask 0 with RTF_UP and RTF_GATEWAY set, lowest metric first (VPN split routes are ignored), and a malformed route table is a clean error (review N9). It fails closed when the gateway is unknown or not private, logs a startup notice, and `compose.yaml` publishes only `127.0.0.1:8787` (pinned by a test). | `tests/test_local_peers.py`, `tests/test_packaging.py::TestCompose`, `TestN9RouteParsing::*` |
| A pasted secret is stored as a credential *name* (bulk import) | Strict parser: names are at most 64 characters and are refused if they look like a key; secrets must be at least 8 characters and not just `=` padding. Invalid lines echo neither the provider, the name nor the secret (review F13). | `TestF13BulkImport::*` |
| Database errors leak bound values into logs or exceptions | The engine uses `hide_parameters=True`; audit `details` are checked for secret-like keys inside nested dicts and lists Driver loggers (`aiosqlite`, `asyncpg`, `sqlalchemy.*`) are pinned to WARNING and their lower records are dropped by the log filter, so `KEYLADDER_LOG_LEVEL=DEBUG` never prints SQL parameters (review I1). | `test_info_sql_parameters_hidden`, `test_info_audit_details_checked_inside_lists`, `TestI1NoSqlParameterLogging::*` |
| Server environment exfiltrated through config import or apply (for example `${AWS_SECRET_ACCESS_KEY}` or `${KEYLADDER_MASTER_KEY}` as a secret) | The admin API import rejects secret references entirely. `keyladder apply` only resolves `KEYLADDER_SECRET_*` / `KEYLADDER_CREDENTIAL__*` variables, or names declared with `--allow-env`; Keyladder settings are never allowed. The plan prints `secret <credential> <- ${VAR}` for every reference, and a warning appears when a secret flows to a custom provider created by the same document (review F9). | `test_export_import_round_trip`, `test_apply_rejects_bad_documents`, `TestF9EnvRefs::*` |
| Owner points a custom endpoint at an internal service (SSRF) | One validator for every path (`services.providers.validate_custom_base_url`, which delegates to `catalog.egress.validate_base_url`). It refuses ambiguous numeric hosts (`2130706433`, `0x7f000001`, `127.1`), userinfo, queries and fragments; metadata endpoints, link-local and reserved ranges always; and loopback, private and local names unless the endpoint is `is_local`. A local endpoint given as a literal must be loopback, RFC 1918 or ULA (CGNAT refused). Non-local endpoints need https (review F4). NAT64 (`64:ff9b::/96`) and IPv4-translated forms are judged by the embedded IPv4; local-use NAT64 and IPv4-compatible forms are refused, at config time and in the connect-time EgressGuard (review N8). `settings.base_url` overrides on overridable built-ins (ollama, custom_openai, mock) go through the same validator; the listing and the import plan show the effective URL (review N4). | `TestF4BaseUrl::*`, `TestN8EmbeddedIPv4::*`, `TestN4SettingsBaseUrl::*` |
| Provider calls through an explicit upstream proxy (`KEYLADDER_UPSTREAM_PROXY`) | System proxy variables are ignored, so keys never go to a proxy the owner did not name; loopback providers bypass the proxy; TLS is always verified (an extra CA only with `KEYLADDER_UPSTREAM_CA_BUNDLE`). In proxy mode the proxy resolves provider hosts, so a **public hostname this host cannot resolve is checked by name only** (the resolved-address check cannot run here; the proxy's own egress policy applies). IP literals, local names (`localhost`, `.local`, `.internal`, ...), metadata hosts and every other name rule are still refused, and a hostname that does resolve locally is still checked by address. | `tests/test_upstream_proxy.py` |

### Denial of service

| Threat | Mitigation | Tests |
|---|---|---|
| Large request bodies | `MAX_BODY_BYTES` (10 MiB by default) | `test_body_limit_content_length` |
| Login flood | Atomic throttle (reserved attempts), with bounded memory (at most 10,000 entries, pruned) Blocked entries are never evicted; a table full of blocks refuses new remote keys (fail closed) while loopback keeps a small reserve; IPv6 is keyed by /64 (review N1). | `TestThrottle`, `TestF1Throttle::test_concurrent_login_burst_is_throttled`, `TestN1ThrottleEviction::*` |
| Unbounded list queries or parameters | Every growing list is paginated (limit at most 200 or 500, `offset` at most 10,000,000, cursors at most 64 characters, giving 400 instead of a 500); audit and trace lists use keyset cursors (review F12) | `test_audit_pagination_and_filters`, `test_f12_huge_offset_is_rejected` |
| SQLite lock contention | WAL plus `busy_timeout=10s`; write transactions are short and take the lock up front | `test_second_writer_waits_for_first` |

### Elevation of privilege

| Threat | Mitigation | Tests |
|---|---|---|
| Unauthenticated access to any admin route | A router-level dependency on every route; unknown admin paths authenticate before returning 404 (no surface probing). A test enumerates every OpenAPI admin operation. | `test_every_admin_route_requires_auth`, `test_unknown_admin_path_requires_auth_then_404` |
| Remote exposure by accident | Binding to a non-loopback address is refused unless `ALLOW_REMOTE=true`; the mock upstream binds to loopback only | `test_refuses_remote_bind_without_opt_in`, `test_serve_refuses_remote_bind`, `test_mock_upstream_loopback_only` |
| Mass-assignment of unexpected fields | Every request model uses `extra="forbid"` | `test_unknown_fields_rejected` |

## OWASP API Security Top 10 (2023)

How each risk of the [OWASP API Security Top 10 2023](https://owasp.org/API-Security/editions/2023/en/0x11-t10/)
applies to Keyladder's two APIs (`/v1` data plane, `/admin/api` control plane), where the control is
implemented and which tests check it. The STRIDE tables above have the details.

| Risk | Control | Implemented in | Tests |
|---|---|---|---|
| **API1 Broken object level authorization** | A virtual key belongs to one project; routes, models, credentials (`allowed_projects`) and limits are resolved for that project only, and the effective permissions are the intersection of project and key. Traces and ledger rows carry the project and key. The control plane has a single owner, so it has no cross-tenant objects. | `security/virtual_keys.py`, `services/inference_runtime.py` (principal), `routing/engine.py` (scope filters) | `test_project_isolation`, eval `security.credential-project-scope`, `security.key-scope`, `test_models_endpoint_lists_only_what_the_key_may_use` |
| **API2 Broken authentication** | 256-bit virtual keys stored as SHA-256 digests with a constant-time compare and one generic `401`; Argon2id owner password, throttled login reserved before verification; opaque sessions plus a per-session request token; one-time setup token printed only to the console; https required for remote sign-in. | `security/virtual_keys.py`, `security/passwords.py`, `security/throttle.py`, `security/sessions.py`, `security/csrf.py`, `services/owner.py` | `TestVirtualKeyFormat`, `test_forged_cookie`, `TestF1Throttle::*`, `test_setup_token_flow`, `TestF14RequestToken::*`, `TestF11RemotePlainHttp::*` |
| **API3 Broken object property level authorization** | Response models never carry secrets, ciphertext or data keys (fingerprint and last 4 characters only); every request model forbids unknown fields, so mass assignment (for example setting `secret_version` or `owner_id`) is refused; a virtual key is shown once. | `api/admin/*` response and request models (`StrictModel`, `extra="forbid"`) | `test_create_never_returns_secret`, `test_owner_cannot_read_ciphertext_columns`, `test_unknown_fields_rejected`, `test_secrets_never_leak_anywhere` |
| **API4 Unrestricted resource consumption** | Request body cap (`KEYLADDER_MAX_BODY_BYTES`) and input bounds (messages, tools, JSON depth, `max_tokens`); atomic admission against every limit (requests, tokens, cost, concurrency) before each upstream attempt; attempt cap and route deadline; paginated lists with bounded limits and offsets; one eval run and one probe run at a time. | `app.py` (body limit), `protocol/openai_chat.py`, `quota/admission.py`, `services/inference.py`, `api/admin/common.py` | `test_body_limit_content_length`, `test_input_limits`, `test_100_concurrent_requests_against_a_10_request_limit`, `test_deadline_bounds_a_slow_upstream`, `test_f12_huge_offset_is_rejected`, eval `policy.attempt-cap`, `spending.concurrency-100` |
| **API5 Broken function level authorization** | Two separate credentials for two surfaces: virtual keys are refused on `/admin` and session cookies on `/v1`; every admin route requires the owner session (enumerated from OpenAPI); keys can be restricted to endpoints (`allowed_endpoints`). | `api/deps.py`, `api/admin/__init__.py`, `api/v1.py` | `test_virtual_key_rejected_on_admin`, `test_session_cookie_is_not_accepted_on_v1_and_keys_not_on_admin`, `test_every_admin_route_requires_auth`, `test_endpoint_scoped_key_is_refused_elsewhere_with_a_clear_403` |
| **API6 Unrestricted access to sensitive business flows** | Spending money is the sensitive flow: paid usage is off by default and needs explicit confirmation on every path plus a per-credential opt-in; unknown prices never route to paid; cost limits and a kill switch; live probes need explicit consent. | `services/app_settings.py`, `routing/engine.py` (paid rule), `quota/admission.py`, `api/admin/probes.py` | `test_paid_usage_requires_confirmation`, `TestF3PaidUsageViaImport::*`, eval `spending.paid-ceiling-enforced`, `spending.unknown-price-paid`, `policy.free-to-paid-blocked`, `test_kill_switch_refuses_traffic` |
| **API7 Server-side request forgery** | Clients never choose an upstream URL. Owner-configured base URLs pass one validator (metadata, link-local, reserved and ambiguous hosts refused; private and loopback only for endpoints marked local; https for non-local); the connect-time egress guard re-checks resolved addresses; redirects are never followed. | `catalog/egress.py`, `services/providers.py`, `providers/http.py` | `TestF4BaseUrl::*`, `TestN8EmbeddedIPv4::*`, `test_no_follow_redirects_true_anywhere`, `test_proxy_mode_still_refuses_local_and_metadata_targets` |
| **API8 Security misconfiguration** | Safe defaults: loopback bind (remote needs `KEYLADDER_ALLOW_REMOTE`), Host allowlist, CSP and security headers, no CORS, no `/docs`, generic 500s; container runs non-root with a read-only root filesystem and the port on host loopback only. | `settings.py`, `api/middleware.py`, `app.py`, `Dockerfile`, `compose.yaml` | `test_refuses_remote_bind_without_opt_in`, `TestHostHeader`, `test_security_headers`, `test_no_cors_on_admin`, `test_unhandled_errors_have_no_stack_trace`, `tests/test_packaging.py` |
| **API9 Improper inventory management** | One process, one documented surface: `openapi.json` is generated from the code and CI fails on drift; the schema is served only to the signed-in owner; `/version` names the build; no debug or legacy endpoints; deprecated behaviour goes through the CHANGELOG. | `scripts/export_openapi.py`, `.github/workflows/ci.yml`, `api/health.py` | CI "OpenAPI schema is up to date", `TestI3OpenApi::*`, `test_every_admin_route_requires_auth` |
| **API10 Unsafe consumption of APIs** | Provider responses are untrusted: envelopes, tool calls and strict JSON schemas are validated before success; malformed responses fall back (non-streaming) or end the stream with an error; the credential's own secret is scrubbed from upstream output and error text; `Retry-After` is parsed, capped and never slept on. | `providers/base.py`, `providers/openai_compat.py`, `services/inference_scrub.py`, `security/redaction.py` | eval `reliability.malformed-response`, `security.malicious-upstream-payload`, `protocol.strict-json-schema`, `test_hostile_upstream_echoing_the_secret_is_scrubbed`, `test_exact_secret_and_truncation` |

## Key management (fail closed)

- **First run.** A key file is generated only when the database has never been initialised with a key
  **and** holds no credentials. A loud log message says to back it up. The file is created with
  `O_EXCL` and mode 0600 (`test_first_run_generates_0600_key`).
- **Missing or wrong key.** A missing key, or a key different from the one the database canary was made
  with, stops startup with `master_key_missing` or `master_key_mismatch`. Nothing is generated, wiped or
  re-encrypted (`test_missing_key_fails_closed_without_wiping`, `test_wrong_key_fails_closed`).
- **Rotation (crash-safe at every step; review F7).** Rotation proceeds in this order:
  1. Take a pre-rotation backup, sealed with the current key.
  2. Write the current key durably to `master.key.bak-<ts>` (0600, fsynced). It is kept until the
     operator deletes it.
  3. Write the new key to `master.key.new` (or the `--output` file for env-based keys), then fsync the
     file and its directory **before** the database commit.
  4. In one transaction, shielded from cancellation: verify the old key against the canary, decrypt every
     credential (self-test), re-wrap its DEK, verify the re-wrapped secret, recompute its fingerprint, and
     replace the canary. Any failure rolls everything back (`test_refuses_on_corrupt_credential`).
  5. If anything fails, re-read the database. The pending key is deleted **only** if the database still
     uses the old key; otherwise it is kept and a recovery message is logged.
  6. Atomically rename `.new` over `master.key` and fsync the directory.
  - Startup promotes a `.new` file that verifies against the database, and renames (never deletes) a
    stale `.new` that does not.
  - Fault injection covers every step (`TestF7RotationCrashSafety::*`,
    `test_interrupted_rotation_is_completed_on_startup`).
- **Restore.** Restore first authenticates the archive (MAC) and checks the key against the backup's canary
  and every credential. It then refuses more than one owner, revokes sessions, and restores atomically
  (`test_restore_requires_matching_key`, `test_backup_restore_and_rotation`, `TestF5BackupAuthentication::*`,
  `TestF6AtomicRestore::*`).

## Test hygiene

`tests/conftest.py` installs a network guard. It fails any socket connection or DNS lookup to a
non-loopback address, and it removes proxy environment variables, because a loopback proxy would
otherwise tunnel past the socket check. No test uses real API keys (`tests/test_network_guard.py`).

## Residual risks (honest list)

1. **Anyone who can read `data/`** (or the process environment) gets the master key and the database.
   That defeats envelope encryption. Encryption protects database copies and backups, not a compromised
   host. OS keychain integration is not implemented.
2. **Login throttling is in memory.** It resets on restart, and per-username backoff lets an attacker who
   can reach the login endpoint delay the owner's sign-in for up to 15 minutes at a time. This is
   acceptable for the loopback default; with `ALLOW_REMOTE`, put the admin UI behind a reverse proxy with
   its own authentication or rate limiting.
3. **SSRF via hostnames and DNS rebinding.** Configuration-time validation does not resolve hostnames.
   A public name that resolves (now or later) to a private address passes it. The data-plane egress
   layer re-checks resolved addresses before connecting; connections are not pinned to the validated IP.
4. **Localhost is shared across ports.** Browsers send the `keyladder_session_<port>` cookie to *every*
   port on `localhost`/`127.0.0.1`, so a hostile or log-leaking local web app can capture it.
   - Without the request token (origin-scoped storage, sent as a header), the cookie is useless. However,
     JavaScript running *on the Keyladder origin* (an XSS) could read that token.
   - A local process that can read the owner's browser profile defeats both.
   - Mitigation: use a dedicated hostname such as `keyladder.localhost` (add it to
     `KEYLADDER_ALLOWED_HOSTS`) to keep Keyladder's cookies apart from other localhost apps.
   - Compatibility: the dashboard must store the token from the login/setup response and send it on
     every request; a lost token means signing in again.
5. **`redact_secrets` is best-effort pattern matching.** Unusual key formats are only scrubbed when the
   exact secret is passed in (`extra_secrets`). The structured-log allowlist is the primary control.
6. **The setup token is shown in the console and in the URL.** Anyone who can read the server's console or
   logs before setup completes can claim the owner account. `Referrer-Policy: no-referrer` and query-free
   access logs limit further spread.
7. **No TLS in-process.** HSTS is only sent when the request is https, either directly or through
   `KEYLADDER_TRUSTED_PROXIES`. `KEYLADDER_INSECURE_HTTP=true` deliberately gives up transport security
   for remote sign-in.
   - **Container-local mode relies on the port mapping.** If someone publishes the container port on all
     interfaces (`8787:8787`) while `KEYLADDER_CONTAINER_LOCAL`/`LOCAL_PEERS` is set, LAN clients arrive
     through the same gateway and are treated as local: http sign-in, non-`Secure` cookie. Keyladder cannot
     see the host-side mapping. Mitigations: the compose file and docs pin `127.0.0.1:`, the setting is off
     in the image, and a startup notice is logged. Other containers on the same Docker network use their own
     addresses, not the gateway, so they are not trusted.
8. **Restore and rotation require the server to be stopped.** They are CLI-only and are not guarded by a
   lock against a running server on the same database. Running them concurrently with the server is
   unsupported.
9. **Single-owner enforcement is application-level.** It relies on the setup lock and an owner count
   check; there is no schema constraint. A database writer outside Keyladder can still insert owners.
10. **Old backups.** Archives made before format v2 are unauthenticated and are refused; re-create
    backups after upgrading. Backups are bound to the master key that made them, so rotate, then back up
    again.
11. **Windows.** Restrictive ACLs are not set automatically; follow the guidance above.
12. **Retention.** `trace_retention_days` and `audit_retention_days` are stored, but no pruning job exists
    yet; the integration reconciler must implement it. Until then, traces grow without bound.
    (Implemented since: `services/reconciler.py` prunes traces and audit events by retention.)
13. **Audit log integrity.** The owner (or anyone with database access) can delete audit rows; there is no
    hash chain or signing.
14. **CSP style nonce for the dashboard.** The policy is `style-src 'self'` everywhere. Only the SPA's
    HTML document adds a per-response `'nonce-…'` (also exposed as `<meta name="csp-nonce">`), because
    Radix menus, popovers and selects inject one scroll-lock `<style>` element at runtime. Any script
    on the page can read that nonce; scripts are still restricted to same-origin files.
15. **Single owner.** There are no roles, MFA or WebAuthn in v1.
16. **Content capture stores what users send.** When the owner turns it on, scrubbing removes known keys
    only: names, addresses, health data or secrets in an unusual format are stored as sent, in plain text
    in the database (not envelope-encrypted), and are readable by anyone with dashboard access or a copy of
    the database until they expire (24 h by default) or are purged. Keep it off unless you are debugging.
