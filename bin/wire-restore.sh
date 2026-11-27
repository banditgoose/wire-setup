#!/bin/bash
# Restore a wire-backup.sh folder into the RUNNING cluster.
# DESTRUCTIVE: replaces everything in Cassandra (brig galley gundeck spar), the wire-server Postgres DB
# and MinIO with the backup. Wire is down for the duration (~10-20 min).
#   bin/wire-restore.sh $BACKUP_DIR/20261114-033000 --yes [--only cassandra,postgres,s3]
# Full disaster recovery (cluster gone, e.g. `minikube delete`): see OPERATIONS.md (Restore):
# rebuild the cluster, put the backup's deploy-values.tgz back BEFORE bin/deploy-wire.sh (same
# secrets), deploy, then run this.
#
# Steps: check the backup holds every archive the requested components need (nothing live is touched
# before that) -> scale Wire to 0 -> Cassandra: drop keyspaces, recreate from the backed-up schema,
# `nodetool import` the snapshot sstables -> Postgres: drop/create DB, pg_restore -> MinIO: replace
# /export, restart -> Elasticsearch: delete the user index so wire-after-boot.sh reindexes from Cassandra
# -> scale up, wire-after-boot.sh (helm upgrade wire-server = ES index + reindex, ordered restart).
# Any failure exits non-zero and leaves Wire scaled to 0: fix the cause and re-run (every step starts
# from scratch, so a re-run is safe). A failed Cassandra import keeps the unpacked sstables in the pod.
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
CASS=cassandra-ephemeral-0
KEYSPACES="brig galley gundeck spar"
RESTORE=/var/lib/cassandra/restore   # in the Cassandra pod, on the data volume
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
[ -n "${ONLY//,/}" ] || die "--only needs at least one of cassandra, postgres, s3"
for c in ${ONLY//,/ }; do
  case $c in cassandra|postgres|s3) ;; *) die "unknown component '$c' in --only (cassandra, postgres, s3)";; esac
done
log "backup: $(head -1 "$B/MANIFEST.txt")"
# Backups made before the manifest fix list a checksum of MANIFEST.txt itself, taken while it was still
# being written; that line can never match, so it is left out (every other file is verified).
(cd "$B" && sed -n '/  MANIFEST\.txt$/d; /^[0-9a-f]\{64\}  /p' MANIFEST.txt | sha256sum -c --quiet) || die "checksum mismatch in $B"

# Preflight, before anything live is touched: the checksums above only cover the files that are there,
# so a missing or empty archive must be caught here and not after the keyspaces are dropped.
need=""
if want cassandra; then
  need="cassandra-snapshot.tgz"
  for ks in $KEYSPACES; do need="$need cassandra-schema-$ks.cql"; done
fi
if want postgres; then need="$need postgres.dump"; fi
if want s3; then need="$need s3-export.tgz"; fi
for f in $need; do
  [ -s "$B/$f" ] || die "$B/$f is missing or empty; nothing was changed"
done
if want cassandra; then
  # awk reads the whole listing: `grep -q` would end the pipe early and fail it under pipefail (SIGPIPE).
  sstables=$(tar tzf "$B/cassandra-snapshot.tgz" | awk '/-Data\.db$/ {n++} END {print n+0}') \
    || die "cassandra-snapshot.tgz is not a readable tar archive; nothing was changed"
  [ "$sstables" -gt 0 ] || die "cassandra-snapshot.tgz holds no *-Data.db sstable (empty snapshot); nothing was changed"
  log "preflight: cassandra-snapshot.tgz holds $sstables sstables"
fi
if want postgres; then
  head -c 5 "$B/postgres.dump" | grep -qx PGDMP || die "postgres.dump is not a pg_dump custom-format archive; nothing was changed"
fi
if want s3; then
  tar tzf "$B/s3-export.tgz" >/dev/null || die "s3-export.tgz is not a readable tar archive; nothing was changed"
fi
for f in k8s-secrets.yaml deploy-values.tgz; do
  [ -s "$B/$f" ] || log "WARNING: $f is not in this backup (not used by this script, but a full disaster recovery needs it)"
done
$K get pvc data-cassandra-ephemeral-0 >/dev/null || die "no persistent Cassandra (deploy with bin/deploy-wire.sh first)"

log "scaling Wire backends + nginz to 0"
WIRE="deploy/nginz deploy/brig deploy/galley deploy/gundeck deploy/cargohold deploy/spar deploy/background-worker sts/cannon"
# From here on a failure leaves Wire down on purpose (half-restored data must not be served): say so.
wire_state="Wire stays scaled to 0 until the cause is fixed and this script is re-run."
trap 'rc=$?; [ $rc -eq 0 ] || log "ERROR: restore did NOT complete (exit $rc). $wire_state"' EXIT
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
  $K exec $CASS -- sh -c "rm -rf $RESTORE && mkdir -p $RESTORE"
  $K exec -i $CASS -- tar xzf - -C $RESTORE < "$B/cassandra-snapshot.tgz"
  $K exec $CASS -- chown -R cassandra:cassandra $RESTORE
  # <ks>/<table>-<32 hex id>/snapshots/<tag>  ->  nodetool import <ks> <table> <dir>
  # One listing of the snapshot dirs that hold sstables (an empty table has none and needs no import).
  # It is read into a variable, not piped into the loop: the loop then runs in this shell, so the
  # counters survive it, and a failed listing stops the restore here.
  dirs=$($K exec $CASS -- sh -c 'cd "$1" || exit 1
    all=$(find . -type d -path "*/snapshots/*" -prune) || exit 1
    for d in $all; do if ls "$d"/*-Data.db >/dev/null 2>&1; then echo "${d#./}"; fi; done' sh $RESTORE) \
    || die "cassandra: cannot list the unpacked snapshot in $CASS:$RESTORE"
  imported=0; failed=""
  while read -r dir; do
    [ -n "$dir" ] || continue
    ks=${dir%%/*}; tdir=${dir#*/}; tdir=${tdir%%/*}; table=${tdir%-*}
    if $K exec $CASS -- nodetool import "$ks" "$table" "$RESTORE/$dir" </dev/null; then
      log "imported $ks.$table"; imported=$((imported + 1))
    else
      log "ERROR: import failed for $ks.$table"; failed="$failed $ks.$table"
    fi
  done <<<"$dirs"
  if [ -n "$failed" ] || [ "$imported" -eq 0 ]; then
    if [ -n "$failed" ]; then
      log "ERROR: cassandra: nodetool import FAILED for:$failed ($imported table(s) imported)"
    else
      log "ERROR: cassandra: no table was imported (no sstables found in the unpacked snapshot)"
    fi
    log "ERROR: the keyspaces were dropped and are NOT fully restored. The unpacked sstables are kept in"
    log "ERROR: $CASS:$RESTORE for inspection (Cassandra log: $K logs $CASS)."
    exit 1
  fi
  log "cassandra: $imported table(s) imported, none failed"
  $K exec $CASS -- sh -c "rm -rf $RESTORE /tmp/schema-*.cql"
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
# -f: an HTTP error (>= 400) or a transport error must stop the restore, or Wire would come back with the
# OLD search index on top of the restored data. A missing index is not an error (ignore_unavailable).
$K exec deploy/elasticsearch-ephemeral -- sh -c \
  'curl -fsS -u "elastic:$ELASTIC_PASSWORD" -X DELETE "localhost:9200/directory,wire_brig_migrations?ignore_unavailable=true"' \
  || die "elasticsearch: deleting the user index failed (the datastores above ARE restored; the search index is stale)"
echo

log "scaling Wire back up"
wire_state="The datastores are restored and Wire is scaled back up, but lib/wire-after-boot.sh failed: fix the cause and re-run it."
for d in $WIRE; do $K scale "$d" --replicas=1 >/dev/null; done
"$REPO/lib/wire-after-boot.sh"
log "done. Run checks/run-all.sh and log in with an old account."
