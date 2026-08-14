#!/usr/bin/env bash
#
# End-to-end PR3 sidecar smoke test.
#
# It starts the optional Compose profile, enrolls a real per-host key and
# known-host entry, runs the existing PR2 SSH/rsync worker, and proves that a
# second same-absolute-path Codex profile survives in one remote generation.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/docker-compose.yml"
TEST_ROOT="$(mktemp -d /tmp/metermesh-sidecar-smoke.XXXXXX)"
PROJECT="metermesh-sidecar-smoke-$RANDOM"
CONTAINER="metermesh-sidecar-smoke"
HOST_KEY="sidecar-smoke"
PORT="${METERMESH_SIDECAR_SMOKE_PORT:-2240}"
OWNER_DB="$TEST_ROOT/owner/unibase.sqlite3"

if ! command -v docker >/dev/null 2>&1; then
  echo "SKIP: docker is unavailable"
  rm -r "$TEST_ROOT"
  exit 0
fi

compose() {
  HOME="$TEST_ROOT/home" \
  METERMESH_SIDECAR_HOST_KEY="$HOST_KEY" \
  METERMESH_SIDECAR_CONTAINER_NAME="$CONTAINER" \
  METERMESH_SIDECAR_PORT="$PORT" \
  METERMESH_SIDECAR_BIND_ADDRESS="127.0.0.1" \
  METERMESH_SIDECAR_AUTHORIZED_KEYS_FILE="$TEST_ROOT/home/.metermesh/authorized_keys" \
  docker compose -p "$PROJECT" -f "$COMPOSE_FILE" --profile remote-sidecar "$@"
}

cleanup() {
  local status=$?
  compose down -v >/dev/null 2>&1 || true
  rm -r "$TEST_ROOT"
  exit "$status"
}
trap cleanup EXIT INT TERM

mkdir -p "$TEST_ROOT/home/.metermesh" "$TEST_ROOT/owner"
python3 "$SCRIPT_DIR/make_sidecar_fixtures.py" "$TEST_ROOT/home"
ssh-keygen -q -t ed25519 -N "" -f "$TEST_ROOT/owner/client-key" -C "metermesh:$HOST_KEY"
cp "$TEST_ROOT/owner/client-key.pub" "$TEST_ROOT/home/.metermesh/authorized_keys"
chmod 600 "$TEST_ROOT/home/.metermesh/authorized_keys"

compose build metermesh-remote-sidecar >/dev/null
compose up -d metermesh-remote-sidecar >/dev/null

python3 -m remote_worker --db "$OWNER_DB" enroll \
  --host-key "$HOST_KEY" --address 127.0.0.1 --port "$PORT" \
  --identity-file "$TEST_ROOT/owner/client-key" \
  --known-hosts-file "$TEST_ROOT/owner/known_hosts" \
  --remote-codex-root "$TEST_ROOT/home/.codex" \
  --remote-state-db "$TEST_ROOT/home/.codex/state_5.sqlite" \
  --remote-opencode-db "$TEST_ROOT/home/.local/share/opencode/opencode.db" \
  --remote-work-dir /tmp/metermesh \
  --accept-new-host-key >/tmp/metermesh-sidecar-enroll.json

python3 -m remote_worker --db "$OWNER_DB" refresh --host-key "$HOST_KEY" >/tmp/metermesh-sidecar-refresh.json
python3 - "$OWNER_DB" "$TEST_ROOT/owner/replicas/$HOST_KEY/current" <<'PY'
import json
import sqlite3
import sys
from pathlib import Path

database = Path(sys.argv[1])
current = Path(sys.argv[2]).read_text(encoding="utf-8").strip()
generation = database.parent / "replicas" / "sidecar-smoke" / "generations" / current
manifest = json.loads((generation / "manifest.json").read_text(encoding="utf-8"))
roots = manifest["providers"]["codex"]["roots"]
assert len(roots) == 2, roots
all_rollouts = [rollout for root in roots for rollout in root["rollouts"]]
assert len(all_rollouts) == 3, all_rollouts
assert len({rollout["path"] for rollout in all_rollouts}) == 2
assert not list(generation.rglob("state_5.sqlite"))
with sqlite3.connect(database) as connection:
    profiles = connection.execute(
        "select count(distinct profile_key) from active_events where host_key = 'sidecar-smoke' and provider = 'codex'"
    ).fetchone()[0]
    events = connection.execute(
        "select count(*) from active_events where host_key = 'sidecar-smoke' and provider = 'codex'"
    ).fetchone()[0]
assert profiles == 2, profiles
assert events >= 3, events
PY

python3 - "$CONTAINER" \
  "$TEST_ROOT/home/.codex/sidecar-must-not-write" \
  "$TEST_ROOT/home/.codex-work/sidecar-must-not-write" <<'PY'
import json
import subprocess
import sys

container = sys.argv[1]
mounts = json.loads(subprocess.check_output(["docker", "inspect", container], text=True))[0]["Mounts"]
for mount in mounts:
    destination = mount["Destination"]
    if any(part in destination for part in (".codex", ".codex-work", "opencode")):
        assert mount["RW"] is False, mount
for write_target in sys.argv[2:]:
    result = subprocess.run(
        ["docker", "exec", container, "touch", write_target],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stdout + result.stderr
PY

echo "sidecar smoke OK: two Codex profiles, manifest transfer, key enrollment, and read-only mounts"
