#!/bin/bash
# Bring Wire back after a cluster (re)start. Runs as WIRE_USER: called by /etc/init.d/wire-cluster
# after `minikube start`, and by bin/deploy-wire.sh and bin/wire-restore.sh.
#
# The datastores are on persistent volumes, so normally the schema is still there and this only does
# the ordered restart. If a schema is missing (fresh/wiped volume, ephemeral setup, restore), it re-runs
# wire-server's hooks with a helm upgrade: cassandra-migrations + elasticsearch-index-create
# (pre-upgrade) and brig-index migrate-data (post-upgrade, reindexes users from Cassandra). That
# upgrade is idempotent, so it is safe to run on intact data too.
set -uo pipefail
. "$(dirname "$0")/common.sh"
D=$DEPLOY
log "waiting for apiserver"
until $K get --raw /readyz >/dev/null 2>&1; do sleep 5; done

persistent=0
$K get pvc data-cassandra-ephemeral-0 >/dev/null 2>&1 && persistent=1
log "datastores: $([ $persistent = 1 ] && echo persistent '(PVCs)' || echo ephemeral)"

log "waiting for datastores to be Ready"
$K wait --for=condition=Ready pod/cassandra-ephemeral-0 --timeout=15m
$K wait --for=condition=Ready pod -l component=elasticsearch-ephemeral --timeout=10m 2>/dev/null || true
$K wait --for=condition=Ready pod/postgresql-0 pod/rabbitmq-0 --timeout=10m 2>/dev/null || log "postgresql/rabbitmq not Ready yet (continuing)"

need_upgrade=0
if $K exec cassandra-ephemeral-0 -- cqlsh -e "DESCRIBE KEYSPACE brig" >/dev/null 2>&1; then
  log "cassandra: brig keyspace present"
else
  log "cassandra: brig keyspace MISSING"; need_upgrade=1
fi
# ES answers a few seconds after the pod is Ready; give it up to 3 min. 200 = index exists, 404 = missing.
es=000
for _ in $(seq 1 36); do
  es=$($K exec deploy/elasticsearch-ephemeral -- sh -c \
    'curl -s -o /dev/null -w "%{http_code}" -u "elastic:$ELASTIC_PASSWORD" localhost:9200/directory' 2>/dev/null || echo 000)
  case $es in 200|404) break;; esac; sleep 5
done
case $es in
  200) log "elasticsearch: directory index present";;
  404) log "elasticsearch: directory index MISSING"; need_upgrade=1;;
  *)   log "elasticsearch: not answering (HTTP $es); not touching the index";;
esac

if [ $need_upgrade = 1 ]; then
  [ $persistent = 1 ] && log "WARNING: persistent volumes exist but a schema is missing (wiped volume? restore in progress?). Recreating schema; old data is NOT recovered by this - see OPERATIONS.md (Restore)."
  log "helm upgrade wire-server (re-runs migrations / ES index + reindex)"
  $H upgrade wire-server "$D/charts/wire-server" \
    -f "$D/values/wire-server/values.yaml" -f "$D/values/wire-server/secrets.yaml" \
    --wait --timeout 60m || { log "helm upgrade failed"; exit 1; }
else
  log "schema intact, nothing to migrate"
fi

log "restarting Wire backends"
BACKENDS="deploy/brig deploy/galley deploy/gundeck sts/cannon deploy/cargohold deploy/spar deploy/background-worker"
for d in $BACKENDS; do $K rollout restart $d >/dev/null 2>&1 && log "restarted $d"; done
for d in $BACKENDS; do
  $K rollout status $d --timeout=10m >/dev/null && log "ready $d" || log "NOT ready $d"
done
# nginz resolves upstream IPs (e.g. cannon) at start-up: restart it LAST, after backends are ready.
log "restarting nginz"
$K rollout restart deploy/nginz >/dev/null && $K rollout status deploy/nginz --timeout=10m >/dev/null && log "ready deploy/nginz"
log "done"
