#!/bin/bash
# Print the Wire email verification code for an address (demo SMTP can't reliably deliver mail).
# Usage: bin/wire-code.sh you@example.com           (activation / registration code)
#        bin/wire-code.sh --reset you@example.com   (password-reset code)
set -euo pipefail
kind=activation-code; [ "${1:-}" = "--reset" ] && { kind=password-reset-code; shift; }
email=${1:?usage: wire-code.sh [--reset] EMAIL}
. "$(dirname "$0")/../lib/common.sh"
port=$((18100 + RANDOM % 500))
$K port-forward svc/brig $port:8080 >/dev/null 2>&1 &
pf=$!; trap 'kill $pf 2>/dev/null' EXIT
for i in $(seq 1 30); do curl -s -o /dev/null "http://127.0.0.1:$port/i/status" && break; sleep 0.5; done
curl -sS -G "http://127.0.0.1:$port/i/users/$kind" --data-urlencode "email=$email"; echo
