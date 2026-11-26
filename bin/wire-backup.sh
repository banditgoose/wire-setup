#!/bin/bash
# Hot backup of the Wire datastores into a timestamped folder, with simple rotation.
#   bin/wire-backup.sh [--label NAME] [--dest DIR] [--keep N]      (as WIRE_USER, ~2 min, Wire stays up)
# Defaults: --dest $BACKUP_DIR (site.env), keep 7 unlabelled backups (labelled ones, e.g.
# --label before-upgrade, are never rotated away). Nightly: see OPERATIONS.md (Backups).
#
# Contents of <dest>/<YYYYmmdd-HHMMSS>[-label]/  (dir mode 700: it contains secrets)
#   cassandra-snapshot.tgz  `nodetool snapshot` of brig/galley/gundeck/spar (sstables, per-table consistent)
#   cassandra-schema-<ks>.cql
#   postgres.dump           pg_dump -Fc of database wire-server
#   s3-export.tgz           MinIO /export (assets bucket etc.; MinIO's on-disk format -> restore into the
#                           same MinIO release, RELEASE.2023-07-07T07-13-57Z)
#   rabbitmq-definitions.json  queues/exchanges (messages in flight are not backed up)
#   k8s-secrets.yaml        wire-postgresql-secret (the DB password lives only there)
#   deploy-values.tgz       $WIRE_DATA/deploy/values incl. secrets.yaml (zauth keys etc.)
#   MANIFEST.txt            versions, sizes, sha256
# Not backed up: Elasticsearch (rebuilt from Cassandra by the restore), Redis/SQS/SNS (transient).
# Copy backups off the VM (rsync, or --dest on a mounted target). Encrypt them if they leave the
# VM: they contain secrets.
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
DEST=${WIRE_BACKUP_DIR:-$BACKUP_DIR}
KEEP=${WIRE_BACKUP_KEEP:-7}
LABEL=""
while [ $# -gt 0 ]; do
  case $1 in
    --label) LABEL=$2; shift 2;;
    --dest) DEST=$2; shift 2;;
    --keep) KEEP=$2; shift 2;;
    *) echo "usage: $0 [--label NAME] [--dest DIR] [--keep N]"; exit 2;;
  esac
done
case $LABEL in *[!A-Za-z0-9_-]*) echo "label: letters, digits, - and _ only"; exit 2;; esac
CASS=cassandra-ephemeral-0
KEYSPACES="brig galley gundeck spar"
log() { echo "$(date '+%F %T') backup: $*"; }

ts=$(date +%Y%m%d-%H%M%S)
name=$ts${LABEL:+-$LABEL}
out=$DEST/$name
tmp=$out.partial
umask 077
mkdir -p "$DEST" && chmod 700 "$DEST"
avail_mb=$(df -Pm "$DEST" | awk 'NR==2{print $4}')
[ "$avail_mb" -ge 2048 ] || { log "only ${avail_mb} MB free in $DEST, need >= 2048"; exit 1; }
mkdir "$tmp"
tag=wb-$ts
cleanup() {
  $K exec $CASS -- nodetool clearsnapshot -t "$tag" $KEYSPACES >/dev/null 2>&1 || true
  if [ -d "$tmp" ]; then log "FAILED, removing $tmp"; rm -rf "$tmp"; fi
}
trap cleanup EXIT
$K get --raw /readyz >/dev/null

# 1. Cassandra: flush + snapshot (hard links, instant), stream the snapshot dirs out, drop the snapshot.
log "cassandra snapshot $tag"
for ks in $KEYSPACES; do $K exec $CASS -- nodetool flush "$ks"; done  # flush takes ONE keyspace (+ tables)
$K exec $CASS -- nodetool snapshot -t "$tag" $KEYSPACES >/dev/null
for ks in $KEYSPACES; do
  $K exec $CASS -- cqlsh -e "DESCRIBE KEYSPACE $ks" > "$tmp/cassandra-schema-$ks.cql"
  grep -q "CREATE KEYSPACE $ks" "$tmp/cassandra-schema-$ks.cql" || { log "schema dump for $ks looks empty"; exit 1; }
done
$K exec $CASS -- sh -c "cd /var/lib/cassandra/data && find $KEYSPACES -type d -path '*/snapshots/$tag' | tar czf - -T -" \
  > "$tmp/cassandra-snapshot.tgz"
$K exec $CASS -- nodetool clearsnapshot -t "$tag" $KEYSPACES >/dev/null

# 2. PostgreSQL: logical dump (custom format, compressed).
log "postgres pg_dump"
$K exec postgresql-0 -- sh -c 'PGPASSWORD=$(cat "$POSTGRES_POSTGRES_PASSWORD_FILE") pg_dump -U postgres -Fc wire-server' \
  > "$tmp/postgres.dump"
[ -s "$tmp/postgres.dump" ] || { log "empty pg_dump"; exit 1; }

# 3. MinIO (fake-aws-s3): tar of the data dir. Hot copy; assets are write-once, so this is fine.
log "minio /export"
$K exec deploy/fake-aws-s3 -- tar czf - -C /export . > "$tmp/s3-export.tgz"

# 4. RabbitMQ definitions (best effort).
$K exec rabbitmq-0 -c rabbitmq -- rabbitmqctl export_definitions - > "$tmp/rabbitmq-definitions.json" 2>/dev/null \
  || { log "rabbitmq definitions export failed (ignored)"; rm -f "$tmp/rabbitmq-definitions.json"; }

# 5. Secrets/config needed to make the data usable again.
$K get secret wire-postgresql-secret -o yaml > "$tmp/k8s-secrets.yaml"
tar czf "$tmp/deploy-values.tgz" -C "$DEPLOY" values

# 6. Manifest + integrity check of the archives.
for f in "$tmp"/*.tgz; do gzip -t "$f"; done
{
  echo "wire backup $name  host $(hostname)  created $(date -Is)"
  echo "wire-server: $($H list -f '^wire-server$' -o json 2>/dev/null | python3 -I -c 'import json,sys; print(json.load(sys.stdin)[0]["chart"])' 2>/dev/null || echo '?')"
  echo "cassandra: $($K exec $CASS -- nodetool version 2>/dev/null)"
  echo "images: $($K get pods -o jsonpath='{range .items[*]}{.spec.containers[0].image}{" "}{end}' | tr ' ' '\n' | grep -E 'cassandra|postgres|minio/minio|rabbitmq' | sort -u | tr '\n' ' ')"
  echo
  (cd "$tmp" && du -h -- * && sha256sum -- *)
} > "$tmp/MANIFEST.txt"
mv "$tmp" "$out"
log "done: $out ($(du -sh "$out" | cut -f1))"

# 7. Rotation: keep the newest $KEEP unlabelled backups; drop stale .partial dirs older than a day.
ls -1d "$DEST"/20[0-9][0-9][01][0-9][0-3][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9] 2>/dev/null | sort -r | tail -n +$((KEEP + 1)) |
  while read -r old; do log "rotate: removing $old"; rm -rf -- "$old"; done
find "$DEST" -maxdepth 1 -name '*.partial' -type d -mtime +0 -exec rm -rf -- {} + 2>/dev/null || true
