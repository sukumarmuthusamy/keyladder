# Configuration

Keyladder has two kinds of configuration:

1. **Bootstrap settings.** These must be known before the database is reachable: where to listen, where
   the data lives, how to find the master key, and the security switches. They come from environment
   variables (prefix `KEYLADDER_`) or a `.env` file. They are defined in `src/keyladder/settings.py`.
2. **Operational settings.** The owner changes these at runtime (paid usage, kill switch, retention, and so
   on). They are stored in the `app_settings` table and edited through the dashboard or
   `PATCH /admin/api/settings`.

Everything else (providers, credentials, pools, models, routes, projects, keys, limits) is data in the
database. Manage it through the dashboard or admin API, or declaratively with `keyladder apply`.

## Precedence

For bootstrap settings, highest first:

1. Process environment (`KEYLADDER_PORT=9000 keyladder serve`)
2. The `.env` file in the working directory, or the file named by `KEYLADDER_ENV_FILE`
3. Built-in defaults

Command-line options such as `keyladder serve --host/--port` override all three for that invocation. Values
are case-insensitive. List values are comma-separated.

## Bootstrap settings

| Variable | Default | Meaning |
|---|---|---|
| `KEYLADDER_HOST` | `127.0.0.1` | Bind address. A non-loopback address is **refused** unless `KEYLADDER_ALLOW_REMOTE=true`. |
| `KEYLADDER_PORT` | `8787` | Port. |
| `KEYLADDER_DATA_DIR` | `./data` | Holds the SQLite database, the master key file and backups. |
| `KEYLADDER_DATABASE_URL` | `sqlite+aiosqlite:///<DATA_DIR>/keyladder.db` | SQLAlchemy async URL. For PostgreSQL: `postgresql+asyncpg://user:pass@host/db` (install the `postgres` extra). |
| `KEYLADDER_MASTER_KEY` | unset | base64url-encoded 32-byte master key. Takes precedence over the key file. |
| `KEYLADDER_MASTER_KEY_FILE` | `<DATA_DIR>/master.key` | Key file. It is generated with mode 0600 on the first run of a brand-new installation, and a log message tells you to back it up. |
| `KEYLADDER_ALLOW_REMOTE` | `false` | Allow non-loopback binds. This also forces `Secure` session cookies, and remote clients must sign in over https: plain-http setup/login from a non-loopback address returns 400 `tls_required`. Put TLS in front. |
| `KEYLADDER_TRUSTED_PROXIES` | empty | IP addresses of TLS-terminating reverse proxies. Their `X-Forwarded-Proto`/`X-Forwarded-For` headers are trusted (uvicorn `proxy_headers`), so Keyladder sees https and the real client IP. |
| `KEYLADDER_INSECURE_HTTP` | `false` | With `ALLOW_REMOTE`, accept remote sign-in over plain http and drop `Secure` from the cookie. **Not recommended:** the password, setup token and session cross the network in clear text. `serve` prints a red warning. |
| `KEYLADDER_CONTAINER_LOCAL` | `false` | Docker only: treat the container's default gateway (/32, from `/proc/net/route`) like loopback for http sign-in and non-`Secure` cookies. **Assumes the port is published on host loopback only** (`127.0.0.1:8787:8787`). Fails closed if the gateway is missing or not private. Not combinable with `TRUSTED_PROXIES`. See [`deployment.md`](deployment.md). |
| `KEYLADDER_LOCAL_PEERS` | empty | Explicit alternative to `CONTAINER_LOCAL`: comma-separated private CIDRs (RFC 1918, 127/8, ULA), at most /24 (IPv4) or /120 (IPv6), e.g. `172.30.87.1/32`. `0.0.0.0/0`, public, link-local and documentation ranges are refused. Same loopback-publish assumption. |
| `KEYLADDER_ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1]` | Host-header allowlist (DNS-rebinding protection). Entries are exact names, `*.example.com`, or `*` (not recommended). Ports are ignored. |
| `KEYLADDER_TRUSTED_ORIGINS` | empty | Extra origins that the admin Origin check accepts, for example `https://gateway.example.com` behind a TLS proxy. |
| `KEYLADDER_SESSION_IDLE_MINUTES` | `60` | A dashboard session ends after this long without a request. |
| `KEYLADDER_SESSION_ABSOLUTE_HOURS` | `12` | A dashboard session ends this long after sign-in, whatever its activity. |
| `KEYLADDER_MAX_BODY_BYTES` | `10485760` | Request body limit (413 `request_too_large`). |
| `KEYLADDER_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |
| `KEYLADDER_AUTO_MIGRATE` | `true` | Run `upgrade head` on startup. If false, startup refuses an out-of-date schema; run `keyladder migrate`. |
| `KEYLADDER_SETUP_TOKEN_TTL_MINUTES` | `1440` | Lifetime of first-run and reset setup tokens. |
| `KEYLADDER_CREDENTIAL_IMPORT` | `true` | Import `KEYLADDER_CREDENTIAL__*` variables (environment and `.env`) at startup. Set `false` to ignore them. |
| `KEYLADDER_CREDENTIAL_IMPORT_UPDATE` | `false` | Let `KEYLADDER_CREDENTIAL__*` variables overwrite an existing credential whose secret differs. |
| `KEYLADDER_ENV_FILE` | `.env` | Which env file to read. Read from the process environment only (it cannot name itself in a `.env`). |
| `KEYLADDER_DEMO` | `false` | Demo mode: the bundled mock provider runs in process and fake credentials are seeded, so no API key is needed. Same as `keyladder serve --demo`; works from `.env` too. Never combine it with real credentials; remove the demo data with `keyladder demo --remove`. |
| `KEYLADDER_BUILD_SHA` | unset | Git commit of the build, shown by `GET /version` as `git_sha`. The Docker image sets it from the `KEYLADDER_BUILD_SHA` build argument. Without it, a server running from a git checkout reads the commit from `.git`; otherwise `git_sha` is `null`. Only a hexadecimal commit id (7-40 characters) is accepted; anything else is ignored. |
| `KEYLADDER_UPSTREAM_PROXY` | empty | Explicit HTTP(S) proxy for every call to a provider, e.g. `http://proxy.example:3128`. See "Upstream proxy" below. |
| `KEYLADDER_UPSTREAM_CA_BUNDLE` | empty | Extra CA bundle (PEM file) trusted for provider calls, e.g. the CA of a TLS-inspecting proxy. |

### Upstream proxy

Keyladder ignores the system proxy variables (`HTTPS_PROXY`, `HTTP_PROXY`, `.netrc`) on purpose: provider
calls carry API keys, so they only go through a proxy you name explicitly.

- `KEYLADDER_UPSTREAM_PROXY=http://proxy.example:3128` sends every provider call through that proxy
  (`http://` or `https://` proxy URLs only). Local providers on loopback (`localhost`, `127.0.0.1`,
  `[::1]`, e.g. Ollama) always connect directly.
- `KEYLADDER_UPSTREAM_CA_BUNDLE=/path/ca.pem` adds a CA bundle to trust for provider TLS, for a proxy that
  inspects TLS. Without it, only the system trust store is used. Certificates are always verified.
- In proxy mode the proxy resolves provider hostnames, and this host may not be able to. A public provider
  hostname that does not resolve locally is then accepted after the name checks alone; IP literals,
  local names (`localhost`, `.local`, `.internal`, ...) and metadata hosts are still refused. See the
  threat model.
- Both settings are read at startup. The dashboard, admin API and `/v1` clients are unaffected: only
  outbound provider calls use the proxy.

### Credentials from the environment

```
KEYLADDER_CREDENTIAL__<PROVIDER>__<NAME>=<secret>
```

On every startup, each such variable creates the credential `<provider>/<name>` if none exists.

- Names are lower-cased.
- Because environment variable names cannot contain `-`, a provider written as `NVIDIA_NIM` matches the
  slug `nvidia-nim` if that slug exists.
- If the credential exists and the secret's fingerprint differs, Keyladder logs a warning and leaves the
  stored secret unchanged, unless `KEYLADDER_CREDENTIAL_IMPORT_UPDATE=true`.
- Values are read from the environment and from the `.env` file, with the environment winning.
- Values are never logged.
- Deleting an env-imported credential (dashboard, admin API or `keyladder apply --prune`) sticks. Keyladder
  records the deletion, and later startups log a warning (`... deleted by the owner; not re-imported`)
  instead of creating the credential again, even while the variable is still set. Remove the variable to
  silence the warning. To use the key again, add the credential with the same provider and name in the
  dashboard; that clears the record. This also applies to a credential that existed before its variable
  was set: the variable adopts it on the next startup.
- `KEYLADDER_CREDENTIAL_IMPORT=false` turns the import off. Use it when the server may start in a directory
  whose `.env` holds keys you do not want imported. The eval lab and the benchmark always start their
  throwaway gateways with the import off.

Env-imported credentials start with Keyladder's defaults (priority 100, no pool, paid usage not allowed).
Adjust them in the dashboard or with `keyladder apply`.

### Provider base-URL variables from the environment

```
KEYLADDER_PROVIDER__<SLUG>__<VARIABLE>=<value>
```

Some provider profiles have placeholders in their base URL. Cloudflare Workers AI uses
`https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1`, so it needs
`KEYLADDER_PROVIDER__CLOUDFLARE__ACCOUNT_ID=<your account id>`. On every startup, such a variable sets
`settings.<variable>` on the provider (the same value you can set in the dashboard's Providers page or with
`PATCH /admin/api/providers/{slug}` and `{"settings": {"account_id": "..."}}`).

- The slug and variable are lower-cased; `_` in the slug also matches a `-` slug, as for credentials.
- Only variables the provider's profile declares are accepted. Values must be 1-64 letters, digits, `_` or
  `-`, so they can never change the host or add path segments. Anything else is skipped with a warning.
- The value is set when the provider has none. A different stored value (for example one changed in the
  dashboard) is kept with a warning, unless `KEYLADDER_CREDENTIAL_IMPORT_UPDATE=true`.
- These values are not secret. They are read from the environment and `.env`, like credentials, and
  `KEYLADDER_CREDENTIAL_IMPORT=false` turns this import off too.

Until every variable of a provider is set, Keyladder never sends a request to it: its deployments are
rejected with the routing reason `provider_not_configured`, the provider list shows the missing variables,
and the credential test and model discovery refuse with the same reason.

## `.env.example`

`.env.example` in the repository root lists every variable with placeholder or default values. Copy it to
`.env` and edit it. Never commit `.env`; it is ignored by `.gitignore`.

## Operational settings (`app_settings`)

| Key | Default | Meaning |
|---|---|---|
| `paid_usage_enabled` | `false` | Master switch for paid upstream usage. Each credential must also set `paid_allowed`. Turning it on through the API requires `confirm_paid_usage: true`, and the change is audited as `settings.paid_usage`. |
| `kill_switch` | `false` | Refuse all data-plane traffic immediately. |
| `content_capture` | `false` | Opt-in. Store the request messages and the response text of each `/v1/chat/completions`, `/v1/messages` and playground request with its trace (see "Content capture" below). |
| `content_capture_retention_hours` | `24` | How long captured content is kept (1-168 hours), independently of the trace. |
| `trace_retention_days` | `14` | How long request traces are kept. |
| `audit_retention_days` | `90` | How long audit events are kept. |
| `unknown_capability_policy` | `reject` | `reject`, `warn` or `allow`: what routing does when a required capability is unknown. |

### Content capture

Off by default. Traces always store metadata only (the routing decision, attempts, usage, timings);
content capture adds the content of each request for debugging, with these rules:

- **What.** The client's `messages` (plus the Anthropic `system` prompt) and the response text (assistant
  content and tool-call names and arguments; for streams, what was streamed). Embeddings are never
  captured. Each part is capped at 64,000 characters (`truncated` is then set).
- **Where.** A separate `trace_contents` row per trace, shown as "Captured content" on the trace page only
  when present. It is never part of the trace or audit exports, backups, the config export or eval reports.
- **Scrubbing, before anything is written.** Every stored provider credential secret (with its JSON-escaped,
  base64 and percent-encoded forms), the caller's virtual key, and known key shapes (`sk-…`, `AIza…`,
  `gsk_…`, `nvapi-…`, `kl-…`, `Bearer …`, `api_key=…`) are replaced with `[REDACTED]`. Anything else the
  user sent (names, addresses, unusual secrets) is stored as sent.
- **Retention.** `content_capture_retention_hours` (default 24). The reconciler deletes expired content on
  every pass (every 30 s); deleting a trace deletes its content. Turning capture off stops new capture;
  content already stored stays until it expires or is purged.
- **Purge.** Settings → "Purge captured content now", or `POST /admin/api/content/purge`, deletes all of it
  at once (audited as `content.purge`; trace metadata stays).
- **Backups.** Never included: `keyladder backup` skips the `trace_contents` table, so content cannot
  outlive its retention in an archive.

Who can read it: anyone with dashboard access. See [`security/threat-model.md`](security/threat-model.md).

## Declarative configuration: `keyladder apply`

```
keyladder export -o keyladder.yaml       # non-secret configuration
keyladder apply keyladder.yaml --dry-run
keyladder apply keyladder.yaml           # upsert by name; idempotent
keyladder apply keyladder.yaml --prune   # also delete projects/pools/credentials/routes/limits not in the file
```

`apply` first syncs the bundled model catalog (as the server does at startup), so a file can name catalog
models on a fresh database. A complete free-tier example (Groq, two Gemini accounts, NVIDIA, Cloudflare and
OpenRouter `:free`, with conservative limits and their sources) is in
[`examples/free-tier-ladder.yaml`](../examples/free-tier-ladder.yaml).

**How objects are matched.** Each object is matched by its natural key:

| Object | Natural key |
|---|---|
| Project | slug |
| Pool | name |
| Credential | provider + name |
| Model | provider + model_id |
| Route | name |
| Limit | name |
| Provider | slug |

Only the fields present in the document are applied. A route config change creates a new route version
and **publishes it directly**: `apply` is config-as-code, reviewed where the file lives, so it skips the
dashboard's draft step and its synthetic checks (the config is still validated). A draft saved in the
dashboard is left alone and shows as stale. `export` writes published configs only, never drafts. See
[ADR 0010](adr/0010-route-drafts-and-publishing.md).

**Secrets.** Secrets may only appear as environment references, and only to variables meant for
Keyladder. The following are accepted:

- `secret: ${KEYLADDER_SECRET_OPENAI_PRIMARY}`
- `KEYLADDER_CREDENTIAL__*` variables
- a name you declare explicitly with `keyladder apply FILE --allow-env MY_VAR` (repeatable)

Rejected:

- a literal secret
- a missing variable
- any other variable, for example `${AWS_SECRET_ACCESS_KEY}`
- a Keyladder setting such as `${KEYLADDER_MASTER_KEY}`

The plan, including `--dry-run`, lists every variable it reads as `secret <provider>/<name> <- ${VAR}`, and
warns when a secret would be sent to a custom provider created by the same document. A secret is required
to create a credential. For an existing credential, the secret is rotated only if its fingerprint differs.

**Same rules as the endpoints.** `apply` and import write providers and settings through the same service
functions as the dedicated admin endpoints:

- A built-in provider slug can never be made `custom`.
- `base_url` and `is_local` only apply to custom providers.
- The custom flag of an existing provider never changes.
- Base URLs go through the egress validator.
- Turning `paid_usage_enabled` on requires `--confirm-paid-usage` (CLI) or `confirm_paid_usage: true`
  (import API), and is audited as `settings.paid_usage`.

**Portable references.** The document refers to other objects by name rather than id:

| Reference | Written as |
|---|---|
| A credential's pool | pool name |
| A credential's allowed projects | project slugs |
| Credential model assignments | upstream model ids |
| Limit scope: project | project slug |
| Limit scope: pool | pool name |
| Limit scope: credential | `provider/name` |
| Limit scope: model | `provider/model_id` |
| Limit scope: key | public id |

**What is not exported.** Virtual keys are left out because they are secrets. Create them in the dashboard
or through `POST /admin/api/keys`.

**From the admin API.** `POST /admin/api/config/import` accepts the same document. `dry_run` defaults to
true. The endpoint rejects secret references; apply those with the CLI on the server host.

## Dashboard sessions

The session cookie is `keyladder_session_<port>` (`HttpOnly`, `SameSite=Strict`, and `Secure` over https or
with remote access). Login and setup also return a random **request token** (`csrf_token`). The dashboard
must keep it in origin-scoped storage and send it as `X-CSRF-Token` on **every** `/admin/api` request.
`GET /admin/api/session` never returns it: it reports `token_required: true` when a cookie arrives without a
valid token, and the dashboard then signs in again. Browsers share cookies across all ports of `localhost`,
so consider serving Keyladder on a dedicated name such as `keyladder.localhost` (add it to
`KEYLADDER_ALLOWED_HOSTS`).

## File permissions

On POSIX, `DATA_DIR` and `DATA_DIR/backups` are created with mode 0700, and the SQLite database, key file and
backups with mode 0600, whatever the umask. An existing data directory that other users can read is logged
as a warning. On Windows, keep `DATA_DIR` inside your user profile (for example `%LOCALAPPDATA%\keyladder`),
or restrict it with `icacls <dir> /inheritance:r /grant:r %USERNAME%:F`.

## Backups and keys

| Command | What it does |
|---|---|
| `keyladder backup [-o FILE]` | Writes a consistent archive (secrets stay encrypted; **the master key is not included**). The manifest is authenticated with an HMAC keyed from the master key (format v2). Also available as `POST /admin/api/backup`. |
| `keyladder restore FILE [--force]` | Stop the server first. Needs the matching master key: the archive's MAC is checked, and every credential is test-decrypted, before anything is written. Modified or pre-v2 archives are refused, and so are backups with more than one owner. The target must be empty unless you pass `--force`, which first writes `backups/pre-restore-<ts>.zip`. The restore is a single transaction, so on any error the original database is untouched. All restored sessions are revoked: sign in again. |
| `keyladder rotate-master-key [--new-key-file F] [--output F] [--force]` | Stop the server first. The command refuses while a server holds the lock on the same data directory (`DATA_DIR/server.lock`; `--force` skips the check). A server it cannot see, for example on another host sharing the PostgreSQL database, notices the rotation itself: it compares the database canary with its in-memory key whenever its routing configuration is rebuilt and inside every credential write, and answers `503 master_key_rotated` ("restart Keyladder") instead of serving traffic or wrapping a new secret with the old key. Takes a pre-rotation backup, saves the old key as `master.key.bak-<timestamp>` and the new one as `master.key.new` (both fsynced) *before* committing, then re-wraps every data key in one transaction after a decrypt self-test, and finally renames `.new` over `master.key`. If interrupted at any point, the next start recovers: a `.new` that the database uses is promoted, and an unused one is set aside as `.new.stale-<ts>`. With an env-based key, it writes the new key to `--output`; update `KEYLADDER_MASTER_KEY` before restarting. |
| `keyladder reset-owner` | Prints a one-time link that creates or resets the owner account. All sessions are revoked when the reset completes. |
