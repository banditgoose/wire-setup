#!/bin/bash
# Calls: coturn (1:1) and, when enabled in /etc/default/wire-calls, sftd (group calls).
# Host-side checks + brig config + a real TURN allocation with brig-issued credentials.
# The public https://sftd.<domain> name can't be tested from this host (a service host can't
# reach its own Service VIPs): test it from another tailnet device (OPERATIONS.md).
. "$(dirname "$0")/lib.sh"
SFTD=0; MIN_PORT=$TURN_MIN_PORT; MAX_PORT=$TURN_MAX_PORT; DOMAIN=$TS_DOMAIN
[ -r /etc/default/wire-calls ] && . /etc/default/wire-calls
D() { eval docker "$*"; }

section "Calls: coturn on the host ($TS_IP)"
check "init script installed and enabled" sh -c 'ls /etc/rc2.d/S??wire-calls'
st=$(D "inspect -f '{{.State.Status}} restarts={{.RestartCount}}' wire-coturn" 2>/dev/null)
case "$st" in running*) pass "container wire-coturn $st";; *) fail "container wire-coturn: ${st:-absent}";; esac
ss -lnu | grep -qF "$TS_IP:3478" && pass "UDP $TS_IP:3478 listening" || fail "UDP $TS_IP:3478 not listening"
ss -lnt | grep -qF "$TS_IP:3478" && pass "TCP $TS_IP:3478 listening" || fail "TCP $TS_IP:3478 not listening"
if ss -lnu | grep -qE '0\.0\.0\.0:3478|\*:3478|172\.30\.[0-9.]+:3478'; then warn "3478 also bound on a non-tailnet address"; fi
turn=$(kc get cm turn -o 'jsonpath={.data.turn-servers-v2\.txt}' 2>/dev/null)
grep -qx "turn:$TS_IP:3478" <<<"$turn" && grep -qx "turn:$TS_IP:3478?transport=tcp" <<<"$turn" \
  && pass "brig turn-servers-v2 -> turn:$TS_IP:3478 (udp+tcp)" || fail "brig turn-servers-v2: $(tr '\n' ' ' <<<"$turn")"
# shared secret: compare hashes only (config is root:nogroup 0640 -> needs sudo -n)
kh=$(kc get secret brig -o 'jsonpath={.data.turn-secret\.txt}' 2>/dev/null | base64 -d 2>/dev/null | sha256sum | cut -c1-16)
ch=$(sudo -n sed -n 's/^static-auth-secret=//p' /etc/wire-calls/turnserver.conf 2>/dev/null | tr -d '\n' | sha256sum | cut -c1-16)
if [ -z "$ch" ] || [ "$ch" = "$(printf '' | sha256sum | cut -c1-16)" ]; then warn "can't read /etc/wire-calls/turnserver.conf (sudo -n); secret match only proven by the TURN probe"
elif [ "$kh" = "$ch" ]; then pass "coturn static-auth-secret == brig turn secret (sha256 prefix $kh)"
else fail "coturn secret differs from brig's (re-run bin/install-calls.sh)"; fi
errs=$(D "logs --since 24h wire-coturn" 2>&1 | grep -iE 'error|cannot|fail' | grep -vcE 'peer IP .* denied|401 ratelimit allow list' || true)
[ "${errs:-0}" -eq 0 ] && pass "no errors in coturn log (24h)" || warn "$errs error-ish lines in 'docker logs wire-coturn'"

if [ "$SFTD" = 1 ]; then
  section "Calls: sftd on the host"
  st=$(D "inspect -f '{{.State.Status}} restarts={{.RestartCount}}' wire-sftd" 2>/dev/null)
  case "$st" in running*) pass "container wire-sftd $st";; *) fail "container wire-sftd: ${st:-absent}";; esac
  ss -lnt | grep -qF "$TS_IP:8585" && pass "sftd HTTP $TS_IP:8585 listening" || fail "sftd HTTP $TS_IP:8585 not listening"
  curl -s -m 5 http://127.0.0.1:49090/metrics | grep -q '^sft_build_info' && pass "sftd metrics (127.0.0.1:49090) report sft_build_info" || fail "sftd metrics not answering"
  H=(-H "Host: sftd.$DOMAIN" -H 'X-Forwarded-Proto: https')
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 10 "${H[@]}" "$INGRESS/sft/")
  case "$code" in 000|502|503|504) fail "ingress sftd.$DOMAIN/sft/ -> HTTP $code (backend unreachable)";; *) pass "ingress sftd.$DOMAIN/sft/ -> HTTP $code (routed to host sftd)";; esac
  acao=$(curl -s -o /dev/null -D - -m 10 -X OPTIONS "${H[@]}" -H "Origin: https://webapp.$DOMAIN" \
         -H 'Access-Control-Request-Method: POST' "$INGRESS/sft/" | tr -d '\r' | sed -n 's/^[Aa]ccess-[Cc]ontrol-[Aa]llow-[Oo]rigin: //p')
  [ "$acao" = "https://webapp.$DOMAIN" ] && pass "CORS preflight allows https://webapp.$DOMAIN" || fail "CORS preflight: allow-origin='$acao'"
  J=$(tailscale status --json 2>/dev/null)
  python3 -I -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if 'svc:sftd' in (d['Self'].get('CapMap') or {}).get('service-host',[{}])[0] else 1)" <<<"$J" \
    && pass "svc:sftd approved (service-host)" || fail "svc:sftd not approved (admin console + autoApprovers)"
  tailscale serve status --json 2>/dev/null | grep -q '"svc:sftd"' && pass "svc:sftd has serve config" || fail "svc:sftd has no serve config (sudo WITH_SFTD=1 bin/serve-wire.sh)"
  PROBE_ARGS=--expect-sft
fi

section "TURN probe with brig-issued credentials"
if python3 -I "$(dirname "$0")/calls_probe.py" --min-port "$MIN_PORT" --max-port "$MAX_PORT" ${PROBE_ARGS:-}; then
  pass "calls_probe.py"; else fail "calls_probe.py (see output above)"; fi
summary
