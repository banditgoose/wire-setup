#!/bin/bash
# Run every check layer; exit non-zero if any layer fails. Usage: ./run-all.sh [layer...]
# Default: host tailscale k8s wire persistence calls. SKIP_E2E=1 leaves out the two tests that log in
# to Wire (wire_e2e.py, calls_probe.py). A layer that exits 3 tested nothing: shown as SKIP, never as
# PASS, and it does not fail the run.
cd "$(dirname "$0")"
layers=${*:-host tailscale k8s wire persistence calls}
rc=0; summary=""
for l in $layers; do
  ./check-$l.sh; r=$?
  case $r in 0) res=PASS;; 3) res="SKIP (not run, nothing tested)";; *) res=FAIL; rc=1;; esac
  summary+="$(printf '%-12s %s' "$l" "$res")\n"
done
printf '\n== Overall ==\n%b' "$summary"
exit $rc
