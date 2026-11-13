#!/bin/bash
# Flush datastores to disk before the cluster is stopped (called by /etc/init.d/wire-cluster stop,
# i.e. also on VM shutdown/reboot). Best effort, bounded time; never blocks the stop.
#  - Cassandra: `nodetool drain` flushes memtables and stops accepting writes (the commitlog would be
#    replayed anyway, but a drained node starts faster and loses nothing from the 10 s commitlog window).
#  - PostgreSQL: CHECKPOINT shortens crash recovery.
# After a drain, Cassandra rejects writes until the pod restarts: only run this right before a stop.
. "$(dirname "$0")/common.sh"
K="$K --request-timeout=10s"
log() { echo "$(date '+%F %T') before-stop: $*"; }
$K get --raw /readyz >/dev/null 2>&1 || { log "apiserver not reachable, skipping"; exit 0; }
if $K get pvc data-cassandra-ephemeral-0 >/dev/null 2>&1; then
  if timeout 120 $K exec cassandra-ephemeral-0 -- nodetool drain >/dev/null 2>&1; then log "cassandra drained"
  else log "cassandra drain failed/timed out"; fi
  if timeout 60 $K exec postgresql-0 -- sh -c 'PGPASSWORD=$(cat "$POSTGRES_POSTGRES_PASSWORD_FILE") psql -U postgres -c CHECKPOINT' >/dev/null 2>&1
  then log "postgresql checkpoint"; else log "postgresql checkpoint failed"; fi
else
  log "ephemeral datastores, nothing to flush"
fi
exit 0
