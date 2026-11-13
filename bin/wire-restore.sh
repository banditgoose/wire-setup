#!/bin/bash
# Restore a wire-backup.sh folder into the RUNNING cluster.
# DESTRUCTIVE: replaces everything in Cassandra (brig galley gundeck spar), the wire-server Postgres DB
# and MinIO with the backup. Wire is down for the duration (~10-20 min).
#   bin/wire-restore.sh $BACKUP_DIR/20261114-033000 --yes [--only cassandra,postgres,s3]
# Full disaster recovery (cluster gone, e.g. `minikube delete`): see OPERATIONS.md (Restore):
# rebuild the cluster, put the backup's deploy-values.tgz back BEFORE bin/deploy-wire.sh (same
# secrets), deploy, then run this.
#
# Steps: scale Wire to 0 -> Cassandra: drop keyspaces, recreate from the backed-up schema, `nodetool
# import` the snapshot sstables -> Postgres: drop/create DB, pg_restore -> MinIO: replace /export, restart
# -> Elasticsearch: delete the user index so wire-after-boot.sh reindexes from Cassandra -> scale up,
# wire-after-boot.sh (helm upgrade wire-server = ES index + reindex, ordered restart).
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
CASS=cassandra-ephemeral-0
KEYSPACES="brig galley gundeck spar"
log() { echo "$(date '+%F %T') restore: $*"; }
die() { log "ERROR: $*"; exit 1; }

B=${1:-}; shift || true
YES=0; ONLY="cassandra,postgres,s3"
while [ $# -gt 0 ]; do
  case $1 in --yes) YES=1;; --only) ONLY=$2; shift;; *) die "unknown option $1";; esac; shift
done
[ -n "$B" ] && [ -f "$B/MANIFEST.txt" ] || die "usage: $0 BACKUP_DIR --yes [--only cassandra,postgres,s3]"
[ $YES = 1 ] || die "this REPLACES the live Wire data with $B; re-run with --yes"
want() { case ",$ONLY," in *",$1,"*) return 0;; *) return 1;; esac; }
log "backup: $(head -1 "$B/MANIFEST.txt")"
(cd "$B" && sed -n '/^[0-9a-f]\{64\}  /p' MANIFEST.txt | sha256sum -c --quiet) || die "checksum mismatch in $B"
$K get pvc data-cassandra-ephemeral-0 >/dev/null || die "no persistent Cassandra (deploy with bin/deploy-wire.sh first)"

log "scaling Wire backends + nginz to 0"
WIRE="deploy/nginz deploy/brig deploy/galley deploy/gundeck deploy/cargohold deploy/spar deploy/background-worker sts/cannon"
for d in $WIRE; do $K scale "$d" --replicas=0 >/dev/null; done
for d in $WIRE; do $K rollout status "$d" --timeout=5m >/dev/null 2>&1 || true; done

if want cassandra; then
  log "cassandra: dropping keyspaces $KEYSPACES"
  for ks in $KEYSPACES; do $K exec $CASS -- cqlsh --request-timeout=120 -e "DROP KEYSPACE IF EXISTS $ks"; done
  $K exec $CASS -- nodetool clearsnapshot --all >/dev/null   # DROP auto-snapshots the old data
  for ks in $KEYSPACES; do
    log "cassandra: schema $ks"
    $K exec -i $CASS -- sh -c "cat > /tmp/schema-$ks.cql" < "$B/cassandra-schema-$ks.cql"
    $K exec $CASS -- cqlsh --request-timeout=120 -f "/tmp/schema-$ks.cql"
  done
  log "cassandra: unpacking snapshot"
  $K exec $CASS -- sh -c 'rm -rf /var/lib/cassandra/restore && mkdir -p /var/lib/cassandra/restore'
  $K exec -i $CASS -- tar xzf - -C /var/lib/cassandra/restore < "$B/cassandra-snapshot.tgz"
  $K exec $CASS -- chown -R cassandra:cassandra /var/lib/cassandra/restore
  # <ks>/<table>-<32 hex id>/snapshots/<tag>  ->  nodetool import <ks> <table> <dir>
  $K exec $CASS -- sh -c 'cd /var/lib/cassandra/restore && find . -type d -path "*/snapshots/*" -prune' |
  while read -r dir; do
    ks=$(echo "$dir" | cut -d/ -f2); tdir=$(echo "$dir" | cut -d/ -f3); table=${tdir%-*}
    if $K exec $CASS -- sh -c "ls /var/lib/cassandra/restore/$dir/*-Data.db >/dev/null 2>&1" </dev/null; then
      $K exec $CASS -- nodetool import "$ks" "$table" "/var/lib/cassandra/restore/${dir#./}" </dev/null \
        && log "imported $ks.$table" || log "WARNING: import failed for $ks.$table"
    fi
  done
  $K exec $CASS -- rm -rf /var/lib/cassandra/restore /tmp/schema-*.cql
fi

if want postgres; then
  log "postgres: recreating database wire-server from postgres.dump"
  $K exec -i postgresql-0 -- sh -c 'export PGPASSWORD=$(cat "$POSTGRES_POSTGRES_PASSWORD_FILE");
    dropdb -U postgres --force --if-exists wire-server &&
    createdb -U postgres -O wire-server wire-server &&
    pg_restore -U postgres -d wire-server --no-owner --role=wire-server --exit-on-error' < "$B/postgres.dump"
fi

if want s3; then
  log "minio: replacing /export"
  $K exec -i deploy/fake-aws-s3 -- sh -c 'find /export -mindepth 1 -delete && tar xzf - -C /export' < "$B/s3-export.tgz"
  $K rollout restart deploy/fake-aws-s3 >/dev/null && $K rollout status deploy/fake-aws-s3 --timeout=5m >/dev/null
fi

log "elasticsearch: deleting user index (rebuilt from Cassandra by the wire-server upgrade)"
$K exec deploy/elasticsearch-ephemeral -- sh -c \
  'curl -s -u "elastic:$ELASTIC_PASSWORD" -X DELETE "localhost:9200/directory,wire_brig_migrations?ignore_unavailable=true"'; echo

log "scaling Wire back up"
for d in $WIRE; do $K scale "$d" --replicas=1 >/dev/null; done
"$REPO/lib/wire-after-boot.sh"
log "done. Run checks/run-all.sh and log in with an old account."
