#!/bin/bash
# Tailscale: node identity and tag, the 6 services approved and served, certificates. Needs sudo for the cert files.
. "$(dirname "$0")/lib.sh"
section "Tailscale"
J=$(tailscale status --json 2>/dev/null) || { fail "tailscale status"; summary; exit; }
py() { python3 -I -c "import json,sys; d=json.loads(sys.stdin.read()); $1" <<<"$J"; }
[ "$(py 'print(d["BackendState"])')" = Running ] && pass "backend Running" || fail "backend not Running"
py "sys.exit(0 if '$TS_TAG' in (d['Self'].get('Tags') or []) else 1)" && pass "node tagged $TS_TAG" || fail "node not tagged $TS_TAG"
dn=$(py 'print(d["Self"]["DNSName"])')
[ "${dn#*.}" = "$TS_DOMAIN." ] && pass "MagicDNS name $dn" || fail "DNSName $dn is not in $TS_DOMAIN (site.env TS_DOMAIN?)"
py "sys.exit(0 if '$TS_IP' in d['Self']['TailscaleIPs'] else 1)" && pass "tailnet IP $TS_IP" || fail "node does not have TS_IP=$TS_IP"
exp=$(py 'print(d["Self"].get("KeyExpiry") or "")')
[ -z "$exp" ] && pass "key expiry disabled" || warn "key expiry set: $exp"
SC=$(tailscale serve status --json 2>/dev/null)
for s in $SERVICES; do
  py "sys.exit(0 if 'svc:$s' in (d['Self'].get('CapMap') or {}).get('service-host',[{}])[0] else 1)" \
    && pass "svc:$s approved (service-host)" || fail "svc:$s approved (service-host)"
  tgt=$(python3 -I -c "import json,sys; d=json.loads(sys.stdin.read()); s=d.get('Services',{}).get('svc:$s',{}); w=s.get('Web',{}); print(next((h.get('Proxy','') for v in w.values() for h in v.get('Handlers',{}).values()),''))" <<<"$SC")
  [ -n "$tgt" ] && pass "svc:$s serve -> $tgt" || fail "svc:$s has serve config"
  [ -z "$tgt" ] || [ "$tgt" = "$INGRESS" ] || fail "svc:$s target is $tgt, expected $INGRESS"
  sudo -n test -s /var/lib/tailscale/certs/$s.$TS_DOMAIN.crt && pass "cert for $s.$TS_DOMAIN" || warn "no cert yet for $s.$TS_DOMAIN (issued on first request)"
done
summary
