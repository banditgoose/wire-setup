#!/bin/bash
# Wire: helm releases, pods, ingress routing per Host, then the API end-to-end test.
. "$(dirname "$0")/lib.sh"
section "Wire (helm + pods)"
rel=$($H list -A -o json 2>/dev/null)
for r in fake-aws smtp rabbitmq databases-ephemeral postgresql reaper wire-server webapp account-pages team-settings ingress-nginx-controller nginx-ingress-services; do
  s=$(python3 -I -c "import json,sys; d=json.loads(sys.argv[1] or '[]'); print(next((x['status'] for x in d if x['name']=='$r'),'missing'))" "$rel")
  [ "$s" = deployed ] && pass "helm release $r deployed" || fail "helm release $r: $s"
done
bad=$(kc get pods -A --no-headers 2>/dev/null | awk '$4!="Running" && $4!="Completed"{print $1"/"$2"("$4")"}')
[ -z "$bad" ] && pass "all pods Running/Completed" || fail "unhealthy pods: $bad"
nr=$(kc get pods -A --no-headers 2>/dev/null | awk '$4=="Running"{split($3,a,"/"); if(a[1]!=a[2]) print $1"/"$2"("$3")"}')
[ -z "$nr" ] && pass "all running pods ready" || fail "not ready: $nr"
section "Ingress routing ($INGRESS, Host = public name)"
for s in $SERVICES; do
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 10 -H "Host: $s.$TS_DOMAIN" -H 'X-Forwarded-Proto: https' "$INGRESS/")
  case "$code" in 000|404|502|503|504) fail "$s.$TS_DOMAIN -> HTTP $code";; *) pass "$s.$TS_DOMAIN -> HTTP $code";; esac
done
section "API end-to-end"
if [ "${SKIP_E2E:-}" = 1 ]; then
  warn "e2e skipped (SKIP_E2E=1)"
elif python3 -I "$(dirname "$0")/wire_e2e.py"; then pass "wire_e2e.py"; else fail "wire_e2e.py (see output above)"; fi
summary
