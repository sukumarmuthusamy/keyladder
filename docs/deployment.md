# Deployment

Keyladder is a single process with a single data directory. The supported ways to run it are:

1. **Locally with uv** (simplest; the process binds `127.0.0.1`).
2. **Docker / Docker Compose** on your own machine (port published on host loopback).
3. **Behind a TLS reverse proxy** when you really need access from other machines.

Configuration reference: [`configuration.md`](configuration.md). Security background:
[`security/threat-model.md`](security/threat-model.md). Day-to-day operations (backups, upgrades and
rollback, monitoring, incident runbooks): [`operations.md`](operations.md).

## 1. Local (uv)

```bash
uv sync --locked                 # or: make bootstrap   (Windows: pwsh scripts/dev.ps1 bootstrap)
cd web && npm ci && npm run build && cd ..   # optional: build the dashboard (make web)
uv run keyladder serve           # http://127.0.0.1:8787  (make dev)
```

On the first start:

1. Keyladder creates `./data` (mode 0700), the SQLite database and `data/master.key` (0600).
2. It prints a one-time link: `Open http://127.0.0.1:8787/setup?token=…`.
3. **Back up `data/master.key` now.** Store it separately from database backups.

## 2. Docker

### Image

The `Dockerfile` is multi-stage:

| Stage | Base image | What it does |
|---|---|---|
| 1 | `node:22` | Builds the dashboard into `src/keyladder/static/app`. |
| 2 | `python:3.12-slim` + uv | Runs `uv sync --locked --no-dev --extra postgres --no-editable` into `/opt/keyladder` (PostgreSQL driver included). |
| runtime | `python:3.12-slim` | Non-root user `keyladder` (uid 10001); data volume `/data` (0700); `HEALTHCHECK` on `/health/live`; `ENTRYPOINT ["keyladder"]`, `CMD ["serve", "--host", "0.0.0.0"]`. Migrations run on start. |

No secrets are baked into the image. The Dockerfile's base images are build args that default to tags;
the release workflow overrides them with digest-pinned references ([release.md](release.md#base-images)).

```bash
docker build -t keyladder:local .
docker run --rm --name keyladder \
  -p 127.0.0.1:8787:8787 \
  -e KEYLADDER_CONTAINER_LOCAL=true \
  -v keyladder-data:/data \
  keyladder:local
docker logs keyladder        # setup link: open it as http://localhost:8787/setup?token=…
```

### Why `KEYLADDER_CONTAINER_LOCAL`

Inside the container the server must bind `0.0.0.0`, so the image sets `KEYLADDER_ALLOW_REMOTE=true`. Your
browser's requests then arrive from the container's network **gateway** (for example `172.17.0.1`), not
from loopback. Under the remote-access rules that would mean:

- plain-http setup/login is refused (`tls_required`);
- the session cookie is `Secure`.

`KEYLADDER_CONTAINER_LOCAL=true` treats **only the container's default gateway** (a /32 address, read
from `/proc/net/route`) like loopback, for those two decisions only. `KEYLADDER_LOCAL_PEERS=<cidr>[,…]`
is the explicit alternative. It accepts only private ranges (RFC 1918 / ULA), at most /24 for IPv4 and
/120 for IPv6.

**This is only safe when the port is published on host loopback** (`-p 127.0.0.1:8787:8787`). With
`-p 8787:8787`, other machines on your network also arrive through the gateway and would be treated as
local. Never combine these settings with a public port mapping.

Notes:

- Both settings are off by default and cannot be combined with `KEYLADDER_TRUSTED_PROXIES`, so
  forwarded headers never count.
- If the gateway cannot be determined, or is not a private address, the container refuses to start
  (fail closed).
- **Docker Desktop (Windows/macOS):** published ports normally arrive from the network gateway too. If
  sign-in still says `tls_required`, the server log prints `refused plain-http sign-in from <address>`.
  Set `KEYLADDER_LOCAL_PEERS=<address>/32` instead of `KEYLADDER_CONTAINER_LOCAL`.
- The default Host and Origin allowlists already cover `http://localhost:8787` and
  `http://127.0.0.1:8787`.

### Master key in containers

The key is generated in the volume (`/data/master.key`) on first start. Back it up with
`docker cp keyladder:/data/master.key ./master.key.backup`, and keep that copy private.

To supply the key yourself, mount it as a file and set `KEYLADDER_MASTER_KEY_FILE` (for example
`/run/secrets/keyladder_master_key` as a Docker secret). Prefer this over `KEYLADDER_MASTER_KEY`:
environment variables are visible in `docker inspect`, and they end up in compose files and shell history.
Never write the key into `compose.yaml`.

## 3. Docker Compose

```bash
cp .env.example .env           # placeholders only; edit what you need; never commit .env
docker compose up -d --build   # gateway on http://localhost:8787, SQLite in the keyladder-data volume
docker compose logs gateway    # setup link
```

`compose.yaml` does the following:

- Publishes `127.0.0.1:8787:8787` and sets `KEYLADDER_CONTAINER_LOCAL=true`.
- Pins the network to `172.30.87.0/24` (gateway `172.30.87.1`), so the trusted address is predictable.
- Runs with a read-only root filesystem, `cap_drop: [ALL]` and `no-new-privileges`.

### PostgreSQL profile

Set these in `.env`:

```dotenv
KEYLADDER_PG_PASSWORD=<url-safe random, e.g. openssl rand -hex 24>
KEYLADDER_COMPOSE_DATABASE_URL=postgresql+asyncpg://keyladder:<same password>@postgres:5432/keyladder
```

Then start the stack with the profile:

```bash
docker compose --profile postgres up -d --build
```

PostgreSQL 16 runs on the private compose network only (no published port), with its data in the
`keyladder-pg` volume. The password comes from `.env`; compose refuses to start the profile without it.

### Mock upstream profile

```bash
docker compose --profile mock up -d
```

This starts the scripted fake provider in the gateway's network namespace at `http://127.0.0.1:8788`. To
use it, add a custom provider with base URL `http://127.0.0.1:8788/v1` and `is_local=true`.

### Smoke test

`scripts/docker-smoke.sh` (or `pwsh scripts/docker-smoke.ps1`) does the following:

1. Builds the image and starts the stack as project `keyladder-smoke`, so your real volumes are untouched.
2. Waits for `/health/live` and `/health/ready` and for the container health status.
3. Checks the dashboard and the setup-link and container-local log lines.
4. Tears everything down again.

You can also run it with `make smoke`.

## Upgrading

1. Back up first: `keyladder backup` (or `docker compose exec gateway keyladder backup`). Keep the
   master key backup current.
2. Install or pull the new version. Locally that is `git pull && uv sync --locked`; with compose,
   `docker compose build --pull && docker compose up -d`.
3. Migrations run automatically on start (`KEYLADDER_AUTO_MIGRATE=true`). With auto-migration off, run
   `keyladder migrate` first. The server refuses to start on an out-of-date schema.
4. To roll back, restore the pre-upgrade backup with the previous version: see
   [operations.md](operations.md#roll-back-an-upgrade). A migration that fails rolls back on its own.

## Backups and restore

| Task | Local | Compose |
|---|---|---|
| Back up | `keyladder backup [--keep N]` (`make backup`) → `data/backups/keyladder-backup-<ts>.klbak` | `docker compose exec gateway keyladder backup`, then copy the file out with `docker compose cp` |
| Restore (server stopped) | `keyladder restore FILE [--force]` (`make restore FILE=… [FORCE=1]`) | `docker compose stop gateway`, then `docker compose run --rm -v "$PWD/backup.klbak:/restore.klbak:ro" gateway restore /restore.klbak --force`, then `docker compose start gateway` |

Backups are consistent, **encrypted and authenticated** with keys derived from the master key (provider
secrets are additionally encrypted on their own). They **never** contain the master key. `--keep N` prunes
older automatic backups. Older unencrypted `.zip` backups (format v2) still restore, with a warning.

Restore needs the matching master key. It is atomic, and `--force` keeps a pre-restore backup. Restored
sessions are revoked, so sign in again afterwards. Scheduling, retention, restore rehearsal and
master-key rotation: [operations.md](operations.md#back-up).

## Exposing Keyladder beyond localhost

Prefer not to. If you must:

1. Put a TLS-terminating reverse proxy (Caddy, nginx, Traefik) in front of Keyladder and keep Keyladder
   itself on loopback or a private network.
2. Set the following:

   | Setting | Value |
   |---|---|
   | `KEYLADDER_ALLOW_REMOTE` | `true` |
   | `KEYLADDER_ALLOWED_HOSTS` | your public hostname |
   | `KEYLADDER_TRUSTED_ORIGINS` | `https://<hostname>` |
   | `KEYLADDER_TRUSTED_PROXIES` | the proxy's address, so `X-Forwarded-Proto/For` are honoured |

3. Remote sign-in over plain http is refused (`tls_required`). Do **not** use `KEYLADDER_INSECURE_HTTP`
   outside a lab.
4. Do **not** use `KEYLADDER_CONTAINER_LOCAL` / `KEYLADDER_LOCAL_PEERS` in this setup; they are refused
   together with trusted proxies anyway.
5. Consider extra authentication at the proxy for `/admin` (the dashboard has a single owner and no MFA)
   and network-level egress controls.

A managed container platform such as Google Cloud Run may become a documented optional path later. It is
not covered here.
