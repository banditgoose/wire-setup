#!/bin/bash
# Kubernetes: cluster up, node Ready, pods healthy, storage, boot script, ingress reachable at the
# configured URL ($INGRESS from lib/common.sh).
. "$(dirname "$0")/lib.sh"
section "Kubernetes (minikube $MK_PROFILE)"
st=$(minikube status -p "$MK_PROFILE" 2>&1)
for k in "host: Running" "kubelet: Running" "apiserver: Running"; do
  grep -q "$k" <<<"$st" && pass "minikube $k" || fail "minikube $k"
done
check "node Ready" sh -c "$K get nodes --no-headers | grep -qw Ready"
bad=$(kc get pods -A --no-headers 2>/dev/null | awk '$4!="Running" && $4!="Completed"{print $1"/"$2"("$4")"}')
[ -z "$bad" ] && pass "all pods Running/Completed" || fail "unhealthy pods: $bad"
notready=$(kc get pods -A --no-headers 2>/dev/null | awk '$4=="Running"{split($3,a,"/"); if(a[1]!=a[2]) print $1"/"$2"("$3")"}')
[ -z "$notready" ] && pass "all running pods fully ready" || warn "not fully ready: $notready"
crash=$(kc get pods -A --no-headers 2>/dev/null | awk '$5+0>=5{print $1"/"$2"("$5" restarts)"}')
[ -z "$crash" ] && pass "no pod with >=5 restarts" || warn "restarting pods: $crash"
check "kube-dns has endpoints" sh -c "$K -n kube-system get endpoints kube-dns -o jsonpath={.subsets[0].addresses[0].ip} | grep -q ."
check "default StorageClass present" sh -c "$K get sc | grep -q '(default)'"
check "boot script wire-cluster enabled" enabled_at_boot wire-cluster
ip=$(minikube -p "$MK_PROFILE" ip 2>/dev/null)
[ "$ip" = "$NODE_IP" ] && pass "node IP $ip" || fail "node IP is '$ip' (site.env NODE_IP=$NODE_IP)"
# host of the configured ingress URL (lib/common.sh: INGRESS_URL, default http://NODE_IP:31772)
ingress_hp=${INGRESS#*://}; ingress_hp=${ingress_hp%%/*}; ingress_host=${ingress_hp%%:*}
[ -z "$ip" ] || [ "$ingress_host" = "$ip" ] || warn "ingress URL $INGRESS does not point at the node IP $ip"
avail=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
[ "$avail" -ge 1024 ] && pass "host MemAvailable ${avail} MiB (>= 1 GiB)" || warn "host MemAvailable only ${avail} MiB"
if kc get svc -A 2>/dev/null | grep -q ingress-nginx; then
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 5 "$INGRESS/healthz")
  [ "$code" != 000 ] && pass "ingress $INGRESS answers (HTTP $code)" || fail "ingress $INGRESS unreachable"
else
  warn "ingress-nginx not deployed yet"
fi
summary
