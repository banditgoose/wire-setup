#!/bin/bash
# Run every check layer; exit non-zero if any layer fails. Usage: ./run-all.sh [layer...]
cd "$(dirname "$0")"
layers=${*:-host tailscale k8s wire persistence calls}
rc=0; summary=""
for l in $layers; do
  ./check-$l.sh; r=$?; [ $r -ne 0 ] && rc=1
  summary+="$(printf '%-10s %s' "$l" "$([ $r -eq 0 ] && echo PASS || echo FAIL)")\n"
done
printf '\n== Overall ==\n%b' "$summary"
exit $rc
