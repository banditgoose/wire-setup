#!/bin/bash
# Tailscale: node identity, then what is served and the certificates clients really get.
# No root, no cert or key files read: everything comes from `tailscale status --json`,
# `tailscale serve status --json` and a TLS handshake with openssl.
#
# Two modes, chosen by HS_URL (site.env):
#   Tailscale SaaS (HS_URL empty): Tailscale Services (svc:*) approved + serve config, each name
#     listed in CertDomains, and the served certificate checked with openssl against TLS_ADDR or,
#     when that is unset, against the Service's own tailnet address (taken from the node's CapMap).
#   Headscale (HS_URL set): no Tailscale Services and no CertDomains exist there, so those checks
#     are left out. TLS is terminated at TLS_ADDR, which is then required.
# Env: CERT_MIN_DAYS (default 14: a certificate that expires sooner fails).
. "$(dirname "$0")/lib.sh"
MIN_DAYS=${CERT_MIN_DAYS:-14}
section "Tailscale ($([ -n "$HS_URL" ] && echo "headscale $HS_URL" || echo "Tailscale SaaS"))"
J=$(tailscale status --json 2>/dev/null) || { fail "tailscale status"; summary; exit; }
# py CODE [ARG...]: run CODE with d = the status JSON and a = the arguments
py() { local code=$1; shift; python3 -I -c "import json,sys; d=json.loads(sys.stdin.read()); a=sys.argv[1:]; $code" "$@" <<<"$J"; }
# served_cert ADDR NAME: 0 = valid for NAME and for MIN_DAYS more, 1 = connected but the certificate
# is invalid, for another name, not served at all or expiring, 2 = no TCP connection to ADDR
served_cert() {
  local out rc
  # no pipe into x509 here: the exit code of s_client (-verify_return_error) must be seen
  out=$(timeout 15 openssl s_client -connect "$1" -servername "$2" -verify_return_error -verify_hostname "$2" </dev/null 2>/dev/null); rc=$?
  grep -q '^CONNECTED(' <<<"$out" || return 2
  [ $rc -eq 0 ] || return 1
  openssl x509 -noout -checkend $((MIN_DAYS*86400)) <<<"$out" >/dev/null 2>&1 || return 1
}

[ "$(py 'print(d["BackendState"])')" = Running ] && pass "backend Running" || fail "backend not Running"
py 'sys.exit(0 if a[0] in (d["Self"].get("Tags") or []) else 1)' "$TS_TAG" && pass "node tagged $TS_TAG" || fail "node not tagged $TS_TAG"
py 'sys.exit(0 if a[0] in (d["Self"].get("TailscaleIPs") or []) else 1)' "$TS_IP" \
  && pass "tailnet IP $TS_IP" || fail "node does not have TS_IP=$TS_IP (it has: $(py 'print(" ".join(d["Self"].get("TailscaleIPs") or []))'))"
exp=$(py 'print(d["Self"].get("KeyExpiry") or "")')
[ -z "$exp" ] && pass "key expiry disabled" || warn "key expiry set: $exp"

if [ -n "$HS_URL" ]; then
  if [ -z "$TLS_ADDR" ]; then
    fail "TLS_ADDR not set (site.env): with headscale the served certificates can only be checked there"
  else
    for s in $SERVICES; do
      served_cert "$TLS_ADDR" "$s.$TS_DOMAIN"
      case $? in
        0) pass "served cert for $s.$TS_DOMAIN valid >= $MIN_DAYS days ($TLS_ADDR)";;
        2) fail "no connection to $TLS_ADDR for the cert of $s.$TS_DOMAIN";;
        *) fail "served cert for $s.$TS_DOMAIN invalid or expires within $MIN_DAYS days ($TLS_ADDR)";;
      esac
    done
  fi
  summary; exit
fi

dn=$(py 'print(d["Self"]["DNSName"])')
[ "${dn#*.}" = "$TS_DOMAIN." ] && pass "MagicDNS name $dn" || fail "DNSName $dn is not in $TS_DOMAIN (site.env TS_DOMAIN?)"
SC=$(tailscale serve status --json 2>/dev/null)
for s in $SERVICES; do
  # first tailnet address of the Service, as approved for this host ("" = not approved)
  vip=$(py 'print((((d["Self"].get("CapMap") or {}).get("service-host") or [{}])[0].get("svc:" + a[0]) or [""])[0])' "$s")
  [ -n "$vip" ] && pass "svc:$s approved (service-host)" || fail "svc:$s approved (service-host)"
  tgt=$(python3 -I -c "import json,sys; d=json.loads(sys.stdin.read() or '{}'); s=d.get('Services',{}).get('svc:'+sys.argv[1],{}); w=s.get('Web',{}); print(next((h.get('Proxy','') for v in w.values() for h in v.get('Handlers',{}).values()),''))" "$s" <<<"$SC")
  [ -n "$tgt" ] && pass "svc:$s serve -> $tgt" || fail "svc:$s has serve config"
  [ -z "$tgt" ] || [ "$tgt" = "$INGRESS" ] || fail "svc:$s target is $tgt, expected $INGRESS"
  listed=0
  py 'sys.exit(0 if a[0] in (d.get("CertDomains") or []) else 1)' "$s.$TS_DOMAIN" && listed=1
  [ $listed = 1 ] && pass "$s.$TS_DOMAIN listed in CertDomains" || fail "$s.$TS_DOMAIN not in CertDomains (no HTTPS certificate can be issued for it)"
  addr=${TLS_ADDR:-${vip:+$vip:443}}
  if [ -z "$addr" ]; then
    fail "served cert for $s.$TS_DOMAIN not checked: no TLS_ADDR and no Service address"
    continue
  fi
  served_cert "$addr" "$s.$TS_DOMAIN"
  case $? in
    0) pass "served cert for $s.$TS_DOMAIN valid >= $MIN_DAYS days ($addr)";;
    2) # A Service address may not accept connections from its own host on every tailscale version:
       # that says nothing about the certificate. Anything after the TCP connect is a real failure.
       if [ -z "$TLS_ADDR" ] && [ $listed = 1 ]; then warn "served cert for $s.$TS_DOMAIN not verified: no connection to $addr from this host (set TLS_ADDR)"
       else fail "no connection to $addr for the cert of $s.$TS_DOMAIN"; fi;;
    *) fail "served cert for $s.$TS_DOMAIN invalid or expires within $MIN_DAYS days ($addr)";;
  esac
done
summary
