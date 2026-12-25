#!/usr/bin/env bash
# VM entrypoint: migrate the state DB, record this boot, start the OpenCode
# server and the idle watcher, then sleep. The machine is stopped by
# `vm-tools watch` via the in-guest Machines API socket (or manually with
# `fly machine stop`); compute billing is per-second.
set -u
export PATH="/root/.opencode/bin:/root/.local/bin:${PATH}"

mkdir -p /data/logs /data/state /root/work
umask 077

# OpenCode server password: use the OPENCODE_PASSWORD Fly secret if set,
# otherwise generate one. Either way it is stored in the state DB (below) and
# is recoverable with `vibectl password` (locally) or
# `vm-tools state get-state --key opencode_password` (on the VM).
if [ -z "${OPENCODE_PASSWORD:-}" ]; then
  OPENCODE_PASSWORD="$(openssl rand -hex 24)"
  export OPENCODE_PASSWORD
fi

# All VM state lives in ONE SQLite DB, $VM_STATE_DIR/state.db (default
# /data/state/state.db), accessed only through `vm-tools state` (one JSON line
# per call). Boot sequence:
#   1. `vm-tools state migrate` — apply pending migrations (idempotent). On a
#      fresh DB this also backfills from the retired loose files under
#      /data/state and /data/summaries, which are left untouched. No loose
#      state file is written or removed any more.
#   2. Record this boot: the password, the start time (the watcher's
#      max-uptime backstop) and a fresh random boot id, each tagged with that
#      boot id. `vm-tools watch` validates the connect pin against the
#      `boot_id` state VALUE, so these writes MUST happen before the watcher
#      starts (and before the server, which reads the password from the env).
# Every call prints exactly one JSON line; `set-state` replies never echo the
# value, so the password does not leak into the logs. A failed write only
# warns: the server still runs with the env password, the VM must not crash.
BOOT_ID="$(openssl rand -hex 16)"

vm-tools state migrate \
  || echo "entrypoint: WARNING: state DB migration failed (see the JSON error above)"
vm-tools state set-state --key opencode_password --value "$OPENCODE_PASSWORD" --boot-id "$BOOT_ID" \
  || echo "entrypoint: WARNING: could not store opencode_password in the state DB"
vm-tools state set-state --key started_at --value "$(date +%s)" --boot-id "$BOOT_ID" \
  || echo "entrypoint: WARNING: could not store started_at in the state DB"
vm-tools state set-state --key boot_id --value "$BOOT_ID" --boot-id "$BOOT_ID" \
  || echo "entrypoint: WARNING: could not store boot_id in the state DB (the connect pin will not work this boot)"

# Persist the OpenCode data dir (session DB etc.) on the volume so session
# history survives stop/start. Rootfs itself is wiped on stop.
mkdir -p /root/.local/share /data/opencode-data
ln -sfn /data/opencode-data /root/.local/share/opencode

# Bind `::` (dual-stack), not 0.0.0.0: fly proxy reaches the machine via its
# private IPv6 address, so an IPv4-only bind is unreachable through it.
# Inside the VM this is fine: the app exposes no fly services, so the port is
# reachable only over the WireGuard private network (fly proxy / fly ssh).
nohup opencode serve --hostname :: --port 4096 >/data/logs/opencode-serve.log 2>&1 &

# Idle watcher (python, from the vm-tools project): reads its password, the
# boot id and the connect pin from the state DB (written above) and stops the
# machine via /.fly/api when no session is running and none was updated
# recently; right before stopping it records the run's LLM cost in the DB.
nohup vm-tools watch >/data/logs/watcher.log 2>&1 &

echo "entrypoint: opencode server on :4096, watcher running (boot $BOOT_ID), pid $$"
exec sleep infinity
