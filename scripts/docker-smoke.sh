#!/usr/bin/env bash
# Build the image, start the compose stack under a throwaway project name, check health, tear down.
#
#   scripts/docker-smoke.sh            # SQLite
#   scripts/docker-smoke.sh postgres   # with the postgres profile (needs KEYLADDER_PG_PASSWORD and
#                                      # KEYLADDER_COMPOSE_DATABASE_URL in the environment or .env)
#
# Uses project name "keyladder-smoke", so your real "keyladder" volumes are never touched. Requires
# Docker with the compose plugin and curl. Port 8787 on 127.0.0.1 must be free.
set -euo pipefail

cd "$(dirname "$0")/.."
PROJECT=keyladder-smoke
PROFILE_ARGS=()
if [[ "${1:-}" == "postgres" ]]; then
  PROFILE_ARGS=(--profile postgres)
fi
compose() { docker compose -p "$PROJECT" ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} "$@"; }

cleanup() {
  echo "--- tearing down"
  compose down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "--- build"
compose build
echo "--- up"
compose up -d

echo "--- waiting for /health/live"
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8787/health/live >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
curl -fsS http://127.0.0.1:8787/health/live && echo
curl -fsS http://127.0.0.1:8787/health/ready && echo

echo "--- container health status"
for _ in $(seq 1 30); do
  status=$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -q gateway)")
  [[ "$status" == "healthy" ]] && break
  sleep 2
done
echo "gateway: $status"
[[ "$status" == "healthy" ]]

echo "--- dashboard and setup link"
code=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8787/)
[[ "$code" == "200" ]] || { echo "dashboard returned $code"; exit 1; }
# Read the logs once: `compose logs | grep -q` can fail under pipefail when grep exits early (SIGPIPE).
logs=$(compose logs gateway 2>&1)
grep -q "setup?token=" <<<"$logs" || { echo "no setup link in logs"; exit 1; }
grep -q "local peers enabled" <<<"$logs" || { echo "container-local notice missing"; exit 1; }

echo "--- non-root, private data dir"
compose exec -T gateway sh -c 'id -u; stat -c "%a" /data' | tr '\n' ' '
echo
echo "smoke test passed"
