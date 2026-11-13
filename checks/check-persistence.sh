#!/bin/bash
# Persistence: PVCs Bound on the hostPath StorageClass, PVs Retain, pods really mount
# the PVCs, hostPath dirs live on the cluster's docker volume (survives minikube stop/start + reboot),
# data present in each store, recent backup. Read-only. The restart proof is persist-test.sh.
. "$(dirname "$0")/lib.sh"
PVCS="data-cassandra-ephemeral-0 elasticsearch-ephemeral-data data-postgresql-0 data-rabbitmq-0 fake-aws-s3"

section "Storage class + provisioner"
[ "$(kc get sc standard -o jsonpath='{.provisioner}' 2>/dev/null)" = k8s.io/minikube-hostpath ] \
  && pass "StorageClass standard is minikube-hostpath" || fail "StorageClass standard missing or not minikube-hostpath"
[ "$(kc -n kube-system get pod storage-provisioner -o jsonpath='{.status.phase}' 2>/dev/null)" = Running ] \
  && pass "storage-provisioner pod Running" || fail "storage-provisioner pod not Running"
src=$(docker exec "$MK_PROFILE" grep ' /tmp/hostpath-provisioner ' /proc/self/mountinfo 2>/dev/null | awk '{print $4}')
case $src in
  */volumes/$MK_PROFILE/_data/hostpath-provisioner) pass "node /tmp/hostpath-provisioner is the docker volume ($src)";;
  *) fail "node /tmp/hostpath-provisioner not backed by docker volume $MK_PROFILE (got '${src:-none}'; /tmp is tmpfs -> data lost on stop)";;
esac

section "PVCs and PVs"
for p in $PVCS; do
  line=$(kc get pvc "$p" -o jsonpath='{.status.phase} {.spec.volumeName} {.spec.storageClassName}' 2>/dev/null)
  set -- $line
  if [ "${1:-}" = Bound ]; then
    pass "pvc $p Bound ($2, class $3)"
    pol=$(kc get pv "$2" -o jsonpath='{.spec.persistentVolumeReclaimPolicy}' 2>/dev/null)
    [ "$pol" = Retain ] && pass "pv $2 reclaimPolicy Retain" || warn "pv $2 reclaimPolicy ${pol:-?} (deleting the PVC deletes the data; patch to Retain)"
    hp=$(kc get pv "$2" -o jsonpath='{.spec.hostPath.path}' 2>/dev/null)
    sz=$(docker exec "$MK_PROFILE" du -sh "$hp" 2>/dev/null | cut -f1)
    [ -n "$sz" ] && pass "data dir $hp present ($sz)" || fail "data dir $hp missing on node"
  else
    fail "pvc $p: ${1:-missing}"
  fi
done

section "Pods mount the PVCs (not emptyDir)"
mounts() { kc get "$1" -o jsonpath='{range .spec.volumes[*]}{.name}={.persistentVolumeClaim.claimName}{.emptyDir}{" "}{end}' 2>/dev/null; }
for spec in "pod/cassandra-ephemeral-0 data data-cassandra-ephemeral-0" "pod/postgresql-0 data data-postgresql-0" \
            "pod/rabbitmq-0 data data-rabbitmq-0"; do
  set -- $spec
  m=$(mounts "$1")
  case " $m " in *" $2=$3 "*) pass "$1 volume $2 -> pvc $3";; *) fail "$1 volume $2 not on pvc $3 ($m)";; esac
done
for spec in "component=elasticsearch-ephemeral storage elasticsearch-ephemeral-data" "app=minio,release=fake-aws export fake-aws-s3"; do
  set -- $spec
  pod=$(kc get pod -l "$1" -o name 2>/dev/null | head -1)
  m=$(mounts "$pod")
  case " $m " in *"=$3 "*) pass "$pod -> pvc $3";; *) fail "${pod:-pod $1} not on pvc $3 ($m)";; esac
done
es_mp=$(kc get deploy elasticsearch-ephemeral -o jsonpath='{.spec.template.spec.containers[0].volumeMounts[?(@.name=="storage")].mountPath}' 2>/dev/null)
[ "$es_mp" = /usr/share/elasticsearch/data ] && pass "elasticsearch data volume at its real data path" || fail "elasticsearch storage mounted at '$es_mp' (ES writes /usr/share/elasticsearch/data)"
kc get sts cassandra-ephemeral -o jsonpath='{.spec.template.spec.containers[0].lifecycle.preStop.exec.command}' 2>/dev/null | grep -q decommission \
  && fail "cassandra still has the ephemeral preStop 'nodetool decommission'" || pass "cassandra has no decommission preStop"

section "Data present in each store"
if ks=$(kc exec cassandra-ephemeral-0 -- cqlsh -e "DESCRIBE KEYSPACES" 2>/dev/null); then
  miss=""; for k in brig galley gundeck spar; do echo "$ks" | grep -qw "$k" || miss="$miss $k"; done
  [ -z "$miss" ] && pass "cassandra keyspaces brig galley gundeck spar" || fail "cassandra keyspaces missing:$miss"
else
  fail "cassandra: cqlsh cannot connect (starting up / down?)"
fi
n=$(kc exec cassandra-ephemeral-0 -- cqlsh -e "SELECT count(*) FROM brig.user" 2>/dev/null | awk '/^ *[0-9]+ *$/{print $1; exit}')
[ -n "$n" ] && pass "brig.user rows: $n" || warn "could not count brig.user"
code=$(kc exec deploy/elasticsearch-ephemeral -- sh -c 'curl -s -o /dev/null -w "%{http_code}" -u "elastic:$ELASTIC_PASSWORD" localhost:9200/directory' 2>/dev/null)
[ "$code" = 200 ] && pass "elasticsearch index 'directory' exists" || fail "elasticsearch index 'directory': HTTP ${code:-?}"
pg=$(kc exec postgresql-0 -- sh -c 'PGPASSWORD=$(cat "$POSTGRES_POSTGRES_PASSWORD_FILE") psql -U postgres -d wire-server -Atc "select count(*) from schema_migrations"' 2>/dev/null)
[ -n "$pg" ] && [ "$pg" -gt 0 ] 2>/dev/null && pass "postgres schema_migrations: $pg" || fail "postgres wire-server schema missing"
b=$(kc exec deploy/fake-aws-s3 -- ls /export 2>/dev/null | tr '\n' ' ')
case " $b " in *" assets "*) pass "minio buckets: $b";; *) fail "minio bucket 'assets' missing ($b)";; esac
kc exec rabbitmq-0 -c rabbitmq -- rabbitmqctl -q list_queues name 2>/dev/null | grep -q . && pass "rabbitmq has queues" || warn "rabbitmq: no queues listed"

section "Backups ($BACKUP_DIR)"
last=$(ls -1d "$BACKUP_DIR"/20*[0-9] "$BACKUP_DIR"/20*-* 2>/dev/null | grep -v '\.partial$' | sort | tail -1)
if [ -n "$last" ] && [ -f "$last/MANIFEST.txt" ]; then
  age_h=$(( ( $(date +%s) - $(stat -c %Y "$last/MANIFEST.txt") ) / 3600 ))
  [ $age_h -le 36 ] && pass "latest backup ${last##*/} (${age_h}h old)" || warn "latest backup ${last##*/} is ${age_h}h old"
else
  warn "no completed backup in $BACKUP_DIR (run bin/wire-backup.sh and schedule it, OPERATIONS.md)"
fi
free=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
[ "$free" -ge 10 ] && pass "host / free: ${free}G" || warn "host / free: ${free}G (PV data + backups share this disk)"
summary
