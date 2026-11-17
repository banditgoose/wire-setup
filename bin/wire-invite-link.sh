#!/bin/bash
# Print the join link for a pending team invitation (no outgoing mail, so invitees never get it).
# Open the link in the invitee's browser: it creates their account inside the team.
# Usage: bin/wire-invite-link.sh invitee@example.org
set -euo pipefail
email=${1:?usage: wire-invite-link.sh EMAIL}
. "$(dirname "$0")/../lib/common.sh"
port=$((18600 + RANDOM % 300))
$K port-forward svc/brig $port:8080 >/dev/null 2>&1 &
pf=$!; trap 'kill $pf 2>/dev/null' EXIT
for i in $(seq 1 30); do curl -s -o /dev/null "http://127.0.0.1:$port/i/status" && break; sleep 0.5; done
inv=$(curl -sS -G "http://127.0.0.1:$port/i/teams/invitations/by-email" --data-urlencode "email=$email")
read -r team id < <(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d["team"], d["id"])' "$inv" 2>/dev/null) \
  || die "no pending invitation for $email"
code=$(curl -sS "http://127.0.0.1:$port/i/teams/invitation-code?team=$team&invitation_id=$id" \
       | python3 -c 'import json,sys; print(json.load(sys.stdin)["code"])')
echo "https://teams.$TS_DOMAIN/join/?team-code=$code"
