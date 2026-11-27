#!/bin/bash
# Persistence proof. DISRUPTIVE: restarts the cluster (Wire down ~5-15 min).
#   persist-test.sh                 seed -> stop/start cluster -> verify -> check-persistence
#   persist-test.sh --via minikube  restart with `minikube stop/start` + wire-after-boot.sh (no sudo)
#   persist-test.sh --seed-only     seed, then reboot the VM yourself ...
#   persist-test.sh --verify-only   ... and verify after the reboot (wire-after-boot must have logged "done")
# Default restart path = the init script, exactly like a reboot. Run it yourself in a terminal: it
# asks for your sudo password once, for the stop/start only. No-root path: --via minikube.
# The init log is world-readable, so reading it needs no privilege.
set -u
cd "$(dirname "$0")"
. ../lib/common.sh
STATE=${PERSIST_STATE:-$HOME/.cache/wire-persist-test.json}
BOOTLOG=$HOME/.cache/wire-persist-test-boot.log
LOG=/var/log/wire-cluster.log
VIA=init; DO_SEED=1; DO_RESTART=1; DO_VERIFY=1
while [ $# -gt 0 ]; do
  case $1 in
    --via) VIA=$2; shift;;
    --seed-only) DO_RESTART=0; DO_VERIFY=0;;
    --verify-only) DO_SEED=0; DO_RESTART=0;;
    --no-restart) DO_RESTART=0;;
    *) sed -n '2,10p' "$0"; exit 2;;
  esac; shift
done

# The init path restarts through sudo and then follows the init log: refuse BEFORE seeding when there
# is no terminal for the password prompt, or when the log can't be read.
if [ $DO_RESTART = 1 ] && [ "$VIA" = init ]; then
  if [ ! -t 0 ]; then
    echo "the init-script restart needs your sudo password: run this in a terminal yourself (or use persist-test.sh --via minikube, no root)"; exit 2
  fi
  if [ ! -r $LOG ]; then
    echo "$LOG is missing or not readable by $(id -un): install the boot script (sudo bin/install-boot.sh) and make the log 0644, or use --via minikube"; exit 2
  fi
fi

if [ $DO_SEED = 1 ]; then
  echo "== seed ($STATE)"
  python3 -I wire_persist.py seed --state "$STATE" || { echo "seed failed; not restarting"; exit 1; }
fi

if [ $DO_RESTART = 1 ]; then
  echo "== restart via $VIA"
  t0=$(date +%s)
  if [ "$VIA" = init ]; then
    n0=$(wc -l < $LOG)
    sudo service wire-cluster stop && sudo service wire-cluster start || exit 1
    until tail -n +$((n0+1)) $LOG | grep -qE ' done$| helm upgrade failed'; do
      [ $(( $(date +%s) - t0 )) -gt 2700 ] && { echo "TIMEOUT waiting for wire-after-boot"; exit 1; }
      sleep 20
    done
    tail -n +$((n0+1)) $LOG | grep -E '^20[0-9-]+ '
  else
    ../lib/wire-before-stop.sh
    minikube stop -p "$MK_PROFILE" && minikube start -p "$MK_PROFILE" --wait=apiserver || exit 1
    ../lib/wire-after-boot.sh | tee "$BOOTLOG"
  fi
  echo "recovered in $(( $(date +%s) - t0 ))s"
  # wire-after-boot must NOT have needed migrations: that would mean the schema (= the data) was gone.
  if [ "$VIA" = init ]; then out=$(tail -n +$((n0+1)) $LOG); else out=$(cat "$BOOTLOG"); fi
fi

rc=0
if [ $DO_RESTART = 1 ]; then
  if echo "$out" | grep -q 'schema intact'; then echo "PASS  wire-after-boot found the schema intact"
  else echo "FAIL  wire-after-boot did not report 'schema intact' (re-ran migrations = data lost?)"; rc=1; fi
fi
if [ $DO_VERIFY = 1 ]; then
  echo "== verify"
  python3 -I wire_persist.py verify --state "$STATE" || rc=1
  ./check-persistence.sh || rc=1
fi
exit $rc
