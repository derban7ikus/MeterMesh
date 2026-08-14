#!/bin/sh
set -eu

host_key="${METERMESH_SIDECAR_HOST_KEY:-}"
case "$host_key" in
  ''|*[!A-Za-z0-9._:-]*)
    echo "METERMESH_SIDECAR_HOST_KEY must be an opaque host key" >&2
    exit 64
    ;;
esac

authorized_input="${METERMESH_SIDECAR_AUTHORIZED_KEYS_INPUT:-/etc/metermesh/authorized_keys}"
if [ ! -f "$authorized_input" ] || [ -L "$authorized_input" ]; then
  echo "sidecar authorized-keys input is unavailable" >&2
  exit 66
fi

work_dir="${METERMESH_SIDECAR_WORK_DIR:-/tmp/metermesh}"
case "$work_dir" in
  /tmp/*) ;;
  *) echo "METERMESH_SIDECAR_WORK_DIR must be below /tmp" >&2; exit 64 ;;
esac

mkdir -p /run/sshd /run/metermesh/authorized_keys "$work_dir"
chmod 0755 /run/sshd
chmod 0700 /run/metermesh /run/metermesh/authorized_keys "$work_dir"
cp "$authorized_input" /run/metermesh/authorized_keys/root
chmod 0600 /run/metermesh/authorized_keys/root

host_key_file=/var/lib/metermesh/ssh/ssh_host_ed25519_key
if [ -L "$host_key_file" ]; then
  echo "sidecar host key must not be a symlink" >&2
  exit 66
fi
if [ ! -f "$host_key_file" ]; then
  ssh-keygen -q -t ed25519 -N "" -f "$host_key_file"
fi
chmod 0600 "$host_key_file"

export METERMESH_SIDECAR_HOST_KEY="$host_key"
export METERMESH_SIDECAR_WORK_DIR="$work_dir"

# sshd does not preserve arbitrary daemon environment variables in a login
# session. The forced-command wrapper reads this owner-controlled, tmpfs-only
# configuration instead.
config_file=/run/metermesh/sidecar.env
{
  printf 'METERMESH_SIDECAR_HOST_KEY=%s\n' "$host_key"
  printf 'METERMESH_SIDECAR_WORK_DIR=%s\n' "$work_dir"
  printf 'METERMESH_REMOTE_CODEX_ROOT=%s\n' "${METERMESH_REMOTE_CODEX_ROOT:-}"
  printf 'METERMESH_REMOTE_STATE_DB=%s\n' "${METERMESH_REMOTE_STATE_DB:-}"
  printf 'METERMESH_REMOTE_OPENCODE_DB=%s\n' "${METERMESH_REMOTE_OPENCODE_DB:-}"
} > "$config_file"
chmod 0600 "$config_file"

if ! /usr/sbin/sshd -t -f /etc/ssh/sshd_config.metermesh; then
  echo "invalid MeterMesh sidecar sshd configuration" >&2
  exit 78
fi

exec /usr/sbin/sshd -D -e -f /etc/ssh/sshd_config.metermesh
