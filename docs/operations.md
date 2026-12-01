# Operations manual

How to run Keyladder day to day: install, upgrade, back up, restore, rotate the master key, roll back,
monitor, and respond to incidents. Every command and endpoint named here exists in this version
(`keyladder --help`, [`openapi.json`](../openapi.json)).

Related: [deployment.md](deployment.md) (install options, Docker, TLS), [configuration.md](configuration.md)
(settings), [data-model.md](data-model.md#backups) (backup format), [quotas.md](quotas.md) (ledger and
limits), [security/threat-model.md](security/threat-model.md), [release.md](release.md) (verifying a
release), [SECURITY.md](../SECURITY.md) (reporting a vulnerability).

Contents:

- [Conventions](#conventions)
- [Install](#install)
- [Upgrade](#upgrade) and [roll back an upgrade](#roll-back-an-upgrade)
- [Back up](#back-up) and [restore](#restore)
- [Rotate the master key](#rotate-the-master-key)
- [Emergency switches](#emergency-switches)
- [Monitoring](#monitoring)
- [Incident runbooks](#incident-runbooks): [leaked provider key](#runbook-leaked-provider-key),
  [leaked virtual key](#runbook-leaked-virtual-key), [stolen dashboard session](#runbook-stolen-dashboard-session),
  [unexpected spend](#runbook-unexpected-spend), [data loss or corruption](#runbook-data-loss-or-corruption),
  [compromised provider](#runbook-compromised-provider), [dependency security advisory](#runbook-dependency-security-advisory)

## Conventions

- Commands run on the machine that hosts Keyladder. With Docker Compose, prefix CLI commands with
  `docker compose exec gateway` (server running) or `docker compose run --rm gateway` (server stopped).
- Commands marked **(server stopped)** refuse or misbehave while the server runs on the same data
  directory: `restore`, `rotate-master-key`.
- Everything in the dashboard is also an admin API call. The API needs the owner session cookie, the
  `X-CSRF-Token` header and a same-origin `Origin` header. In an incident a shell is often faster, so
  the runbooks give the calls. Sign in once per shell, without putting the password on a command line:

  ```bash
  KL=http://127.0.0.1:8787                       # your Keyladder URL
  JAR="$(mktemp)"; chmod 600 "$JAR"              # holds the session cookie: delete it afterwards
  read -rsp 'owner password: ' KL_PW; echo
  CSRF=$(curl -s -c "$JAR" -H "Origin: $KL" -H 'content-type: application/json' --data @- \
    "$KL/admin/api/login" <<<"{\"username\":\"owner\",\"password\":\"$KL_PW\"}" | jq -r .csrf_token)
  unset KL_PW
  kl() { curl -s -b "$JAR" -H "Origin: $KL" -H "X-CSRF-Token: $CSRF" -H 'content-type: application/json' "$@"; }
  kl "$KL/admin/api/me"                          # check: shows the owner
  # when done: kl -X POST "$KL/admin/api/logout"; rm -f "$JAR"
  ```

  The examples below use this `kl` helper. Replace `owner` with your owner username.
- Ids (`KEY_ID`, `CRED_ID`, …) come from the matching list call (`kl "$KL/admin/api/keys"`,
  `kl "$KL/admin/api/credentials"`, …) or from the dashboard.

## Install

See [deployment.md](deployment.md) for the details. In short:

| Way | Commands |
|---|---|
| Local (uv) | `uv sync --locked`, then build the dashboard (`cd web`, `npm ci`, `npm run build`), then `uv run keyladder serve` |
| Docker Compose | `cp .env.example .env`, `docker compose up -d --build`, `docker compose logs gateway` |
| Released image | `docker run … ghcr.io/OWNER/keyladder@sha256:<digest>` after verifying it ([release.md](release.md#verifying-a-release)) |

Right after the first start:

1. Open the one-time setup link from the log and create the owner.
2. **Back up the master key** (`data/master.key`, or `/data/master.key` in the container) to a place
   separate from the database backups: a password manager or an offline medium. Without it, every
   stored provider credential and every backup is unrecoverable.
3. Schedule backups ([below](#back-up)) and check that one restores.

## Upgrade

1. **Back up first**, and keep the file until the new version has run for a while:

   ```bash
   keyladder backup -o data/backups/pre-upgrade-$(date -u +%Y%m%dT%H%M%SZ).klbak
   ```

   Also note the version you are leaving (`keyladder version`, or `GET /version`).
2. Read the CHANGELOG entries between the two versions, especially anything about migrations or
   settings.
3. Install the new version:
   - local: `git fetch --tags && git checkout vX.Y.Z && uv sync --locked`, then rebuild the dashboard;
   - compose: `git checkout vX.Y.Z && docker compose build --pull && docker compose up -d`;
   - released image: change the image digest and restart.
4. Migrations run on start (`KEYLADDER_AUTO_MIGRATE=true`, the default). With auto-migration off, stop
   the server and run `keyladder migrate`. The server refuses to start on an out-of-date schema.
5. Verify: `curl -s $KL/health/ready` is `{"status":"ok"}`, `GET /version` shows the new version, the
   server log has `event=migrated`, and one request through a test key succeeds.

### Roll back an upgrade

`keyladder migrate` only moves forward (to the newest revision the installed version knows); there is no
`migrate --to`. Downgrade scripts exist in the migration files, but they are not a supported tool: they
cannot restore data a migration transformed or dropped. **The rollback is: restore the pre-upgrade
backup with the previous version.**

**If the migration itself failed**, nothing changed. Each upgrade runs in one database transaction (schema
and data; SQLite and PostgreSQL both have transactional DDL), so a failure rolls back to the previous
revision, and the server does not start. This is checked by the eval scenario
`operations.failed-migration`. Reinstall the previous version and start it, then report the failure.

**If the new version started and you want to go back:**

1. Stop the server.
2. Reinstall the previous version (the commands from step 3 of "Upgrade", with the old tag or digest).
3. Restore the pre-upgrade backup into the same database. `--force` is needed because the database is
   not empty, and it writes a `pre-restore-*.klbak` copy of the current state first:

   ```bash
   keyladder restore data/backups/pre-upgrade-<ts>.klbak --force    # (server stopped)
   ```

   The restore recreates the schema at the backup's revision, which the old version understands.
4. Start the server and verify as after an upgrade. Sign in again: restore revokes every session.

What you lose: everything written after the backup, meaning traces, audit events, configuration
changes and **ledger rows**. Usage the providers billed in that window is no longer counted against your
limits. If that window had real traffic, lower the affected daily and monthly caps for the rest of the
period, or settle the difference with an adjustment on the Limits page.

## Back up

```bash
keyladder backup                 # data/backups/keyladder-backup-<UTC timestamp>.klbak
keyladder backup --keep 14       # the same, then keep only the 14 newest automatic backups
keyladder backup -o /path/to/file.klbak
```

- The archive is **encrypted** (AES-256-GCM with a key derived from the master key) and authenticated.
  It holds the whole database except runtime cache state, and never the master key. Format:
  [data-model.md](data-model.md#backups).
- `--keep N` deletes only files named `keyladder-backup-<timestamp>.klbak` (or the older `.zip`) in the
  same directory. Safety copies (`pre-rotation-*`, `pre-restore-*`) and files you named yourself are
  never pruned; delete those by hand when you no longer need them.
- The backup is consistent (one read transaction) and safe to take while the server runs.
- Schedule it, for example with cron: `17 3 * * * cd /srv/keyladder && uv run keyladder backup --keep 14`.
  With compose: `docker compose exec -T gateway keyladder backup --keep 14`, then copy the files off the
  host (`docker compose cp gateway:/data/backups ./backups`).
- Store backups off the machine. The master key is stored separately; anyone with both a backup and the
  key can read every credential.
- **Test a restore** regularly into a scratch directory (next section). The eval scenario
  `operations.backup-restore` checks the round trip on every CI run.

## Restore

**(server stopped)** Restore needs the master key the backup was made with (the key that was current
then: after a rotation, older backups need the **old** key).

```bash
keyladder restore FILE                   # into an empty database
keyladder restore FILE --force           # replace a non-empty database (writes pre-restore-<ts>.klbak first)
```

Restore authenticates and decrypts the whole archive, checks every table checksum, and checks that the
key decrypts the canary and every credential before it writes anything. It then replaces the database
in one transaction, so a failure leaves the original untouched. It revokes every restored session and
unused setup token, so sign in again afterwards.

Older unencrypted backups (format v2, `.zip`) still restore, with a warning. Make a new backup
afterwards and delete the old file.

**Rehearse into a scratch directory** (no effect on the live installation):

```bash
mkdir -p /tmp/kl-restore-test && cp data/master.key /tmp/kl-restore-test/
KEYLADDER_DATA_DIR=/tmp/kl-restore-test keyladder restore data/backups/keyladder-backup-<ts>.klbak
KEYLADDER_DATA_DIR=/tmp/kl-restore-test keyladder export | head    # the configuration is there
rm -rf /tmp/kl-restore-test
```

With compose: `docker compose stop gateway`, then
`docker compose run --rm -v "$PWD/backup.klbak:/restore.klbak:ro" gateway restore /restore.klbak --force`,
then `docker compose start gateway`.

## Rotate the master key

Rotate on a schedule you choose, and **immediately** if the key may have leaked.

```bash
keyladder rotate-master-key            # (server stopped) generates a new key
keyladder rotate-master-key --new-key-file /secure/new.key
```

1. It writes a pre-rotation backup (`data/backups/pre-rotation-<ts>.klbak`, sealed with the **old** key).
2. It keeps the old key next to the key file as `master.key.bak-<ts>`.
3. It re-wraps every credential's data key under the new key in one transaction, after checking that
   the old key decrypts all of them. An interrupted rotation is completed on the next start.
4. With `KEYLADDER_MASTER_KEY` (environment) instead of a key file, it writes the new key to `--output`
   and you must set the variable to it before starting.

Then start the server, check one credential (`POST /admin/api/credentials/{id}/test`), back up the new
key separately, and take a fresh backup (old backups need the old key). Delete `master.key.bak-*`
once you no longer need the backups that depend on it. If the old key leaked, also delete those
backups: they are readable with that key.

## Emergency switches

| Switch | Effect | How |
|---|---|---|
| Kill switch | Every new `/v1` request gets `503 kill_switch_active`. Requests already admitted finish (below). | Dashboard **Settings**, or `kl -X PATCH "$KL/admin/api/settings" -d '{"values":{"kill_switch":true}}'` |
| Paid usage off | No paid deployment is admitted; free ones keep working. | `kl -X PATCH "$KL/admin/api/settings" -d '{"values":{"paid_usage_enabled":false}}'` |
| Disable a credential | That credential is skipped at once. | `kl -X POST "$KL/admin/api/credentials/CRED_ID/disable"` |
| Disable a provider | Every credential of that provider is skipped. | `kl -X PATCH "$KL/admin/api/providers/SLUG" -d '{"enabled":false}'` |
| Disable a project | Every key of the project gets `401 invalid_api_key`. | `kl -X PATCH "$KL/admin/api/projects/PROJECT_ID" -d '{"enabled":false}'` |
| Revoke a key | That key gets `401 invalid_api_key`. | `kl -X POST "$KL/admin/api/keys/KEY_ID/revoke"` |

Turn a switch back off with the same call and `false` (`true` for enable). Paid usage needs
`"confirm_paid_usage": true` in the body to turn back on. Every switch is audited.

### Requests already in flight

All these switches act at **admission**. A request admitted before the switch runs to completion: a
started stream keeps streaming to `[DONE]`, and it is settled and traced normally. New requests are refused
immediately ([api.md](api.md#execution-semantics); `tests/integration/test_inflight_streams.py`).

### Stop everything now

When even running streams must end (a leaked key that is being used right now, a runaway agent on a paid
model), stop the process **after** engaging the kill switch, so nothing new is admitted when it comes
back:

```bash
docker compose stop gateway        # or stop `keyladder serve` (Ctrl-C / your service manager)
docker compose start gateway       # the kill switch is persisted: traffic stays refused
```

Clients are disconnected, upstream connections are closed, and the reservations of interrupted attempts
are marked `uncertain` by the reconciler (they stay counted against limits). Resolve them afterwards
(see [Monitoring](#uncertain-and-orphaned-reservations)).

## Monitoring

### Health

| Check | Meaning | Alert when |
|---|---|---|
| `GET /health/live` | the process answers | not 200 (restart; the Docker `HEALTHCHECK` uses it) |
| `GET /health/ready` | started and the database answers | 503 for more than a minute (`starting` = startup not finished or failed; `unavailable` = database down). Requests fail closed with `503 admission_unavailable` meanwhile. |
| `GET /version` | name, version, commit (`git_sha`), protocols | unexpected version after a deploy |
| `GET /admin/api/health/deployments` | per credential × model: `state` (`healthy`, `cooling_down`, `circuit_open`, `half_open`, `quarantined`, `disabled`) and `reason` | any `quarantined` (a provider rejected the key: rotate or re-test it); `circuit_open` for long; every deployment of a route unhealthy |

### Uncertain and orphaned reservations

Each attempt reserves its maximum cost before dispatch. The reconciler (every 30 seconds) releases
reservations that were never dispatched and marks dispatched but unfinished ones `uncertain`: the
provider may have billed them, so they **stay counted** at their reserved amount until you resolve them.
Typical causes: a crash or restart mid-request, a client disconnect, a read timeout.

```bash
kl "$KL/admin/api/ledger/uncertain"                                    # what is open
kl -X POST "$KL/admin/api/ledger/reconcile"                            # run a pass now
# After checking the provider's usage page for that request:
kl -X POST "$KL/admin/api/ledger/ENTRY_ID/resolve" \
  -d '{"action":"settle","input_tokens":1200,"output_tokens":300,"cost_micro":0,"note":"provider dashboard, 2026-11-30"}'
kl -X POST "$KL/admin/api/ledger/ENTRY_ID/resolve" -d '{"action":"release","note":"provider shows no such request"}'
```

Watch the count: a steady trickle is normal after restarts; a growing number means requests are dying
mid-flight (check timeouts and logs). Unresolved rows make limits tighter than reality, never looser.
A row still `reserved` after its lease expired is "orphaned": the reconciler handles it on its next pass,
so a `reserved` row older than a few minutes means the reconciler is not running (check the log for
`event=ledger_reconciled` and for errors).

### Usage, spend and limits

- `GET /admin/api/usage/summary?group_by=credential` (or `project`, `key`, `provider`, `pool`, `model`,
  plus `since`/`until`): totals split by ledger state, so estimates are never mixed with observed usage.
- `GET /admin/api/usage/limits`: every limit with its current effective usage. Alert at about 80 % of a
  cost cap.
- Compare Keyladder's settled cost with each provider's billing page weekly. Keyladder only sees what it
  routes ([quotas.md](quotas.md#what-the-gateway-cannot-see)).

### Logs

Keyladder logs one line per event to stderr: `<time> <LEVEL> <logger>: <message> key=value …`, with only
allowlisted fields (secrets are never logged). Set `KEYLADDER_LOG_LEVEL` (`INFO` by default). Worth an alert:

| Event / text | Meaning |
|---|---|
| `event=master_key_generated` on an existing installation | the data directory or key file was lost or replaced: stop and investigate ([data loss](#runbook-data-loss-or-corruption)) |
| `ERROR` with `event=ledger_lease_lost`, `ledger_settle_lost`, `ledger_lease_renew_failed` | the database was slow or unavailable during a request; check uncertain rows |
| `event=rotation_interrupted`, `key_pending_stale`, `key_promoted` | a master-key rotation was interrupted and completed or set aside on start; verify credentials |
| `event=tls_required` | a remote client tried to sign in over plain http |
| `event=stream_client_stalled` | a client stopped reading a stream; the request was cut |
| `event=data_dir_perms`, `event=key_perms` | the data directory or key file is readable by other users |
| many `owner.login_failed` audit events | password guessing (sign-in is throttled) |

The audit log (`GET /admin/api/audit`, `GET /admin/api/audit/export` as JSON Lines) records every
management change with the actor, and is the first place to look after any incident.

## Incident runbooks

Each runbook is **stop the bleeding → fix → verify**. Work through it in order and write down what you
did and when. Afterwards, export the evidence before retention prunes it (traces are kept 14 days and
audit events 90 by default):

```bash
kl "$KL/admin/api/audit/export?since=2026-11-01T00:00:00Z" > audit.jsonl
kl "$KL/admin/api/traces/export?since=2026-11-01T00:00:00Z" > traces.jsonl    # metadata only, no content
```

### Runbook: leaked provider key

A provider API key stored in Keyladder was exposed (pasted somewhere, committed, seen in a screenshot).

**Stop the bleeding**

1. **Revoke the key at the provider** (its console). This is the only step that stops a third party
   from using it directly. Keyladder cannot do it for you.
2. Disable the credential in Keyladder, so no request fails on a dead key:
   `kl -X POST "$KL/admin/api/credentials/CRED_ID/disable"`. Traffic falls back to the next credential
   in the ladder.

**Fix**

3. Create a new key at the provider and store it (a new data key; version + 1; health is reset):

   ```bash
   read -rsp 'new provider key: ' NEWKEY; echo
   kl -X PUT "$KL/admin/api/credentials/CRED_ID/secret" --data @- <<<"{\"secret\":\"$NEWKEY\"}"; unset NEWKEY
   kl -X POST "$KL/admin/api/credentials/CRED_ID/test"        # listing call, no inference
   kl -X POST "$KL/admin/api/credentials/CRED_ID/enable"
   ```

4. Find how it leaked. If it came out of Keyladder itself (a log, trace, export or error body), that is
   a vulnerability: report it ([SECURITY.md](../SECURITY.md)). If the leak came from a backup together with
   the master key, also [rotate the master key](#rotate-the-master-key).

**Verify**

5. `GET /admin/api/health/deployments?credential=CRED_ID` shows `healthy`; one test request is served
   by that credential (`x-keyladder-credential` header).
6. Check the provider's usage page for calls you did not make between the leak and the revocation.

### Runbook: leaked virtual key

A Keyladder key (`kl-…`) was exposed.

**Stop the bleeding**

1. Revoke it: `kl -X POST "$KL/admin/api/keys/KEY_ID/revoke"`. The next request with it gets `401`.
   Streams already running on it finish ([above](#requests-already-in-flight)). If one must stop now,
   [stop the process](#stop-everything-now).

**Fix**

2. Issue a replacement for the legitimate client. Either create a new key (`POST /admin/api/keys`,
   shown once) or, if you cannot update the client instantly, rotate instead of revoking:
   `kl -X POST "$KL/admin/api/keys/KEY_ID/rotate" -d '{"grace_seconds":300}'` (the old token keeps
   working for 5 minutes). Only use a grace period when the leak is not being exploited.
3. Narrow the new key where possible: `allowed_routes`, `allowed_models`, `allowed_endpoints`,
   `expires_at`, and a per-key cost limit.

**Verify**

4. `kl "$KL/admin/api/traces?key_id=KEY_ID&since=<leak time>"` shows what was done with it. Look for
   unknown models, unusual volume, or paid routes.
5. `GET /admin/api/usage/summary?group_by=key&since=<leak time>` shows its spend. Then follow
   [unexpected spend](#runbook-unexpected-spend) if needed.

### Runbook: stolen dashboard session

The owner's browser session, or the owner password, may be in someone else's hands.

**Stop the bleeding**

1. If you can still sign in, list sessions and revoke all others:

   ```bash
   kl "$KL/admin/api/sessions"
   kl -X DELETE "$KL/admin/api/sessions/SESSION_ID"
   ```

   Change the password (this also revokes every other session):
   `POST /admin/api/me/password` with `current_password` and `new_password` (or the dashboard).
2. If you cannot sign in (the password was changed), use the console on the host. This needs local
   access to the machine, not the old password:

   ```bash
   keyladder reset-owner        # prints a one-time link; completing it revokes every session
   ```

**Fix**

3. Read the audit log since the suspected theft:
   `kl "$KL/admin/api/audit/export?since=<time>" | jq -c '{at:.created_at, actor, action, resource_type, resource_id}'`.
   Undo what you did not do: new keys (revoke them), credential changes, route changes (roll back with
   `POST /admin/api/routes/{id}/rollback`), settings (paid usage, kill switch), new limits.
4. A session can read metadata and can change configuration, but cannot read a stored provider secret
   or an existing virtual key. If credentials were **replaced** (`credential.rotate_secret` in the audit log),
   treat the new secrets as attacker-chosen and replace them.
5. If Keyladder is reachable from other machines, check the TLS proxy, `KEYLADDER_TRUSTED_ORIGINS` and
   whether the dashboard needs extra authentication at the proxy ([deployment.md](deployment.md#exposing-keyladder-beyond-localhost)).

**Verify**

6. `GET /admin/api/sessions` lists only your new session; the audit log shows `owner.setup_reset` or
   `owner.password_change`; signing in with the old password fails.

### Runbook: unexpected spend

Spend is higher than expected: a provider bill, a cost limit near its cap, or an alert.

**Stop the bleeding**

1. Turn paid usage off: `kl -X PATCH "$KL/admin/api/settings" -d '{"values":{"paid_usage_enabled":false}}'`.
   Free routes keep working. If the cause may be free-tier abuse too, or you do not know yet, engage the
   kill switch instead (`"kill_switch": true`), and [stop the process](#stop-everything-now) if running
   streams are costing money right now.

**Fix**

2. Find where it went:

   ```bash
   kl "$KL/admin/api/usage/summary?group_by=key&since=<start>"
   kl "$KL/admin/api/usage/summary?group_by=credential&since=<start>"
   kl "$KL/admin/api/traces?status=success&provider=SLUG&since=<start>&limit=200"
   ```

3. Depending on the cause: revoke or narrow the key ([leaked virtual key](#runbook-leaked-virtual-key));
   remove the paid deployment from the route or its `paid_allowed` flag on the credential; correct a
   wrong price on the model (`PATCH /admin/api/models/{id}`); fix a retry loop in the client.
4. Spend that did not go through Keyladder (the provider key used directly) is a
   [leaked provider key](#runbook-leaked-provider-key).
5. Add or lower cost limits (`metric: cost_micro_usd`, per project or key, per day and month) on the
   Limits page or with `keyladder apply` ([quotas.md](quotas.md#limits)).
6. Resolve `uncertain` rows against the provider's usage page ([Monitoring](#uncertain-and-orphaned-reservations)).

**Verify**

7. `GET /admin/api/usage/limits` shows the new caps. A test request to a paid model is refused while
   paid usage is off. Turn paid usage back on only deliberately (`"confirm_paid_usage": true`).

### Runbook: data loss or corruption

The database is gone, unreadable, or wrong (disk failure, deleted volume, a bad manual edit, a broken
upgrade). Also: `event=master_key_generated` on an installation that already had a key.

**Stop the bleeding**

1. Stop the server so nothing writes on top of the damage. **Do not delete anything yet.** Copy the
   whole data directory (`data/`, or the `keyladder-data` volume) and the PostgreSQL database if you use
   one, as they are.
2. If a new master key was generated over a lost one, do **not** let anything run with it: move the new
   `master.key` aside and put the backed-up key back.

**Fix**

3. Pick the newest backup made with the key you have. Rehearse the restore into a scratch directory
   first ([Restore](#restore)): it checks the archive, every checksum and every credential before writing.
4. Restore it for real: `keyladder restore FILE --force` (server stopped).
5. If the master key itself is lost, credentials cannot be recovered from any backup: restore anyway
   (the configuration and history are readable), then replace every credential secret
   (`PUT /admin/api/credentials/{id}/secret`) with new keys from the providers.
6. Everything after the backup is lost, including ledger rows. Follow the note in
   [Roll back an upgrade](#roll-back-an-upgrade) about lowering caps for the rest of the period.

**Verify**

7. `/health/ready` is ok, a test request succeeds, `POST /admin/api/credentials/{id}/test` passes for each
   credential, `GET /admin/api/usage/limits` looks plausible. Take a new backup and restore-test it.

### Runbook: compromised provider

A provider reports a breach, an endpoint returns hostile content, or a custom endpoint's host was taken
over.

**Stop the bleeding**

1. Disable the provider so no request is routed there:
   `kl -X PATCH "$KL/admin/api/providers/SLUG" -d '{"enabled":false}'`. Routes fall back to other
   providers (check that your ladders have one; otherwise affected routes return errors, which is the safe
   outcome).
2. Revoke the keys you hold for that provider at the provider (their console), assuming they leaked
   with the breach.

**Fix**

3. Store new keys when the provider says it is safe ([leaked provider key](#runbook-leaked-provider-key)
   steps 3–5), then re-enable the provider.
4. For a custom endpoint, check its base URL (`GET /admin/api/providers`) and that it was not changed
   (`provider.update` in the audit log). Keyladder only calls owner-configured base URLs, does not follow
   redirects, and refuses private addresses unless the endpoint is marked local.
5. Responses from that provider in the window reached your clients. Keyladder strips its own credential
   from upstream output, but it does not judge content: tell the client owners which requests were
   served by it (`kl "$KL/admin/api/traces/export?since=<start>" | jq -c 'select(.provider_slug == "SLUG")'`)
   so they can review what their agents did with the output.

**Verify**

6. `GET /admin/api/health/deployments?provider=SLUG` shows the expected state; traces since the change
   show no attempt to that provider until you re-enable it.

### Runbook: dependency security advisory

A CVE or advisory affects a dependency (Python, npm, the base image) or Keyladder itself.

**Stop the bleeding**

1. Decide whether you are exposed: is the affected package in the lock files (`uv.lock`,
   `web/package-lock.json`) or the image, at an affected version, and is the vulnerable code reachable?
   ```bash
   uv export --frozen --no-emit-project --format requirements-txt -o /tmp/req.txt
   uv run pip-audit -r /tmp/req.txt --disable-pip --strict
   (cd web && npm audit --omit=dev)
   trivy image ghcr.io/OWNER/keyladder@sha256:<digest>     # or scan the release SBOM (release.md)
   ```
2. If you are exposed and it is serious, reduce exposure until the fix is out. Keep Keyladder on
   loopback, put the dashboard behind extra authentication at the proxy, or engage the kill switch if the
   data plane is the vulnerable path.

**Fix**

3. Update the dependency: merge the Dependabot pull request (security updates are grouped and not held
   to the weekly schedule) or run `uv lock --upgrade-package NAME` / `npm update NAME` yourself. CI runs
   the full test suite, the audits, the Docker smoke test and the secret scan on it.
4. Cut a patch release ([release.md](release.md#cutting-a-release)). The release scan fails on fixable
   HIGH/CRITICAL vulnerabilities; refresh the base-image digests if the fix is in the base image
   ([release.md](release.md#base-images)).
5. If the advisory is in Keyladder's own code, follow [SECURITY.md](../SECURITY.md) and publish an
   advisory with the release.

**Verify**

6. The audits are clean on the new lock files, the release's Trivy job passed, and the deployed
   `GET /version` shows the patched version. [Upgrade](#upgrade) with a backup first, as always.
