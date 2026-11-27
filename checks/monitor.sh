#!/bin/bash
# wire-monitor: light monitoring from the user crontab, alerts through ntfy (OPERATIONS.md, Monitoring).
#   monitor.sh light            disk, memory, swap, backup age and archives, pod health and restarts,
#                               and, only where they are installed, the Telegram bridge and a
#                               directory sync job (cron every 15 min)
#   monitor.sh full             check layers in MONITOR_FULL_LAYERS with SKIP_E2E=1 (cron hourly)
#   monitor.sh e2e              check layers in MONITOR_E2E_LAYERS with the end-to-end tests (cron daily)
#   monitor.sh --selftest       state machine, measurement and maintenance cases, on demand; takes no run lock
#   monitor.sh --check-install  cron lines, ntfy.env, status freshness. Cheap enough to run from a
#                               scheduled check: it does not run the selftest.
# Measures, hands the numbers to monitor_state.py (thresholds + on-change alerts via ntfy) and prints
# one prefixed line per event. Cron appends the output to logs/monitor.log. Read-only: it only reads
# and measures, it never changes the cluster or the services and never signals a process.
# A full or e2e run with a failing layer keeps its output in logs/monitor-last-fail-MODE.log, because
# logs/monitor-last-MODE.log is emptied at the start of every run.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(dirname "$HERE")
# shellcheck disable=SC1091
. "$HERE/lib.sh"

MODE=${1:-}
MONITOR_STATE_DIR=${MONITOR_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/wire-monitor}
MONITOR_LOG_DIR=${MONITOR_LOG_DIR:-$REPO/logs}
NTFY_ENV=${NTFY_ENV:-${XDG_CONFIG_HOME:-$HOME/.config}/wire-monitor/ntfy.env}
export MONITOR_STATE_DIR MONITOR_LOG_DIR NTFY_ENV

# Where the measurements look. The defaults are the live paths; the selftest points them at a temp dir.
CHECK_DIR=${MONITOR_CHECK_DIR:-$HERE}                                  # holds the check-LAYER.sh scripts
KCTX=${MK_PROFILE:-${KPROFILE:-k8s-wire}}                              # kubectl context (site.env MK_PROFILE)
# Optional extras, not part of this repo. Each is checked only when it is installed and reports
# PASS ("not installed" / "not configured") otherwise:
#   Telegram bridge (separate repo wire-bridges): its init script and pid files
#   directory sync job (wire-sync): its config, log and state file
BRIDGE_INIT=${WIRE_TG_BRIDGE_INIT:-/etc/init.d/wire-tg-bridge}
BRIDGE_RUN_DIR=${WIRE_TG_BRIDGE_RUN_DIR:-/run}                         # wire-tg-bridge-PART.pid, world-readable
SYNC_CONFIG=${WIRE_SYNC_CONFIG:-$HOME/.config/wire-sync/rules.toml}    # present: the sync is set up
SYNC_LOG=${WIRE_SYNC_LOG:-$REPO/logs/wire-sync.log}
SYNC_STATE=${WIRE_SYNC_STATE_DIR:-$HOME/.local/state/wire-sync}/state.json   # rewritten by every completed run

log() { printf '%(%Y-%m-%d %H:%M:%S)T monitor[%s]: %s\n' -1 "${MODE#--}" "$*"; }
prefix() { local l; while IFS= read -r l; do log "$l"; done; }

# ---------------------------------------------------------------- measurement helpers (all read-only)
backup_complete() {   # $1 backup directory: the three data archives exist and are not empty
  local f
  for f in cassandra-snapshot.tgz postgres.dump s3-export.tgz; do [ -s "$1/$f" ] || return 1; done
}

# $1 part (wire|telegram). The init script cannot answer without root tools on PATH, so read what it
# reads: the pid file names the supervisor (run.sh PART). Up means that process is alive, is still that
# supervisor (the pid was not reused) and has a child other than the sleep of its restart backoff.
bridge_part_up() {
  local pf="$BRIDGE_RUN_DIR/wire-tg-bridge-$1.pid" pid="" cmd
  [ -r "$pf" ] || return 1
  read -r pid < "$pf" || true
  [[ $pid =~ ^[0-9]+$ ]] || return 1
  cmd=$(tr '\0' ' ' 2>/dev/null < "/proc/$pid/cmdline") || return 1
  case "$cmd" in *"run.sh $1 "*) ;; *) return 1 ;; esac
  ps -o comm= --ppid "$pid" 2>/dev/null | grep -qvx 'sleep'
}

# $1 log file, $2 now (epoch), $3 window in minutes -> number of error lines younger than the window in
# the last 20 lines. The sync job stamps its own lines (local time) and prints nothing on a quiet good
# run, so an old error stays at the end of the file for weeks: only the time tells old from new. A line
# without a stamp (shell error, Python traceback) takes the time of the stamped line before it, or the
# file's modification time when no stamped line follows it.
sync_error_count() {
  local cut fresh=0
  [ -f "$1" ] || { echo 0; return 0; }
  cut=$(date -d "@$(( $2 - $3 * 60 ))" +%Y-%m-%dT%H:%M:%S) || { echo null; return 0; }
  [ "$(stat -c %Y "$1")" -ge $(( $2 - $3 * 60 )) ] && fresh=1
  tail -n 20 "$1" | awk -v cut="$cut" -v fresh="$fresh" '
    { err = ($0 ~ /ERROR|Traceback|^-?(ba)?sh: |No such file/) }
    /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9] / {
      ts = substr($0, 1, 19); pend = 0
      if (err && ts >= cut) n++
      next
    }
    err { if (ts != "" && ts >= cut) n++; else pend++ }
    END { if (fresh) n += pend; print n + 0 }'
}

# ---------------------------------------------------------------- --selftest
selftest() {
  local rc=0 t out pyout
  # the python summary line is replaced by one final line that also counts the cases below
  pyout=$(python3 -I "$HERE/monitor_state.py" selftest) || rc=1
  grep -v '^selftest: ' <<<"$pyout"
  t=$(mktemp -d) || return 1
  # maintenance: a fresh flag skips checks and alerts; a stale one is ignored and logged
  touch "$t/maintenance"
  out=$(DISK_MIN_FREE_PCT=99 MONITOR_STATE_DIR="$t" MONITOR_LOG_DIR="$t" MONITOR_NOTIFY_CMD=true "$0" light 2>&1)
  if grep -q 'maintenance window active; checks skipped' <<<"$out" && ! grep -q 'ALERT' <<<"$out"; then
    echo "ok maintenance-flag-skips-checks-and-alerts"; else echo "FAIL maintenance-flag-skips-checks-and-alerts"; rc=1; fi
  touch -d '7 hours ago' "$t/maintenance"
  out=$(MONITOR_STATE_DIR="$t" MONITOR_LOG_DIR="$t" MONITOR_NOTIFY_CMD=true MONITOR_FULL_LAYERS="" "$0" full 2>&1)
  if grep -q 'stale maintenance flag ignored' <<<"$out" && [ -f "$t/status" ]; then
    echo "ok stale-maintenance-flag-ignored"; else echo "FAIL stale-maintenance-flag-ignored"; rc=1; fi
  # internal error: one alert, then silence for 24 h, marker cleared by the next good run
  out=$(DISK_MIN_FREE_PCT=bad MONITOR_STATE_DIR="$t" MONITOR_LOG_DIR="$t" MONITOR_NOTIFY_CMD=true MONITOR_FULL_LAYERS="" "$0" full 2>&1)
  if grep -q 'monitor error' <<<"$out" && [ -f "$t/monitor-error.alerted" ]; then
    echo "ok internal-error-is-logged-and-alerted-once"; else echo "FAIL internal-error-is-logged-and-alerted-once"; rc=1; fi
  MONITOR_STATE_DIR="$t" MONITOR_LOG_DIR="$t" MONITOR_NOTIFY_CMD=true MONITOR_FULL_LAYERS="" "$0" full >/dev/null 2>&1
  if [ ! -e "$t/monitor-error.alerted" ]; then echo "ok error-marker-cleared-after-good-run"
  else echo "FAIL error-marker-cleared-after-good-run"; rc=1; fi
  rm -rf "$t"
  selftest_measure || rc=1
  return $rc
}

selftest_measure() {   # failure log kept, backup archives, bridge, sync: temp files only, no cluster call
  local rc=0 t now out b up=0 i
  t=$(mktemp -d) || return 1
  now=$(date +%s)
  mkdir -p "$t/state" "$t/logs" "$t/checks" "$t/run" "$t/sync" "$t/backups/20260101-000000"
  good() { echo "ok $1"; }
  bad() { echo "FAIL $1${2:+ ($2)}"; rc=1; }
  mon() { MONITOR_STATE_DIR="$t/state" MONITOR_LOG_DIR="$t/logs" MONITOR_NOTIFY_CMD=true MONITOR_CHECK_DIR="$t/checks" "$0" "$@" 2>&1; }

  # a failing layer leaves its output in monitor-last-fail-full.log, and a later good run does not wipe it
  printf 'echo marker-of-the-broken-layer\nexit 1\n' > "$t/checks/check-stbad.sh"
  printf 'echo all-fine\n' > "$t/checks/check-stgood.sh"
  out=$(MONITOR_FULL_LAYERS="stgood stbad" mon full)
  if grep -q 'ALERT FAIL layer:stbad' <<<"$out" && grep -q 'marker-of-the-broken-layer' "$t/logs/monitor-last-fail-full.log" 2>/dev/null \
      && grep -q 'failed layers: stbad$' "$t/logs/monitor-last-fail-full.log"; then good failing-layer-output-kept
  else bad failing-layer-output-kept "$out"; fi
  printf 'echo all-fine\n' > "$t/checks/check-stbad.sh"
  out=$(MONITOR_FULL_LAYERS="stgood stbad" mon full)
  if grep -q 'RECOVERED layer:stbad' <<<"$out" && ! grep -q 'marker-of-the-broken-layer' "$t/logs/monitor-last-full.log" \
      && grep -q 'marker-of-the-broken-layer' "$t/logs/monitor-last-fail-full.log"; then good failure-log-survives-the-recovery-run
  else bad failure-log-survives-the-recovery-run "$out"; fi

  # backup archives
  b="$t/backups/20260101-000000"
  : > "$b/MANIFEST.txt"; echo x > "$b/cassandra-snapshot.tgz"; echo x > "$b/postgres.dump"; echo x > "$b/s3-export.tgz"
  if backup_complete "$b"; then good backup-with-all-archives-is-complete; else bad backup-with-all-archives-is-complete; fi
  : > "$b/postgres.dump"
  if ! backup_complete "$b"; then good backup-with-empty-archive-is-incomplete; else bad backup-with-empty-archive-is-incomplete; fi
  rm -f "$b/s3-export.tgz"; echo x > "$b/postgres.dump"
  if ! backup_complete "$b"; then good backup-with-missing-archive-is-incomplete; else bad backup-with-missing-archive-is-incomplete; fi

  # bridge: a stand-in supervisor that ends by itself after 5 s (nothing here signals a process)
  printf 'timeout 5 tail -f /dev/null &\nwait\n' > "$t/run.sh"
  bash "$t/run.sh" wire < /dev/null > /dev/null 2>&1 &
  echo $! > "$t/run/wire-tg-bridge-wire.pid"
  echo $$ > "$t/run/wire-tg-bridge-telegram.pid"   # alive, but not a supervisor: a reused pid
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if BRIDGE_RUN_DIR="$t/run" bridge_part_up wire; then up=1; break; fi
    sleep 0.2
  done
  if [ "$up" = 1 ]; then good bridge-part-with-live-supervisor-is-up; else bad bridge-part-with-live-supervisor-is-up; fi
  if ! BRIDGE_RUN_DIR="$t/run" bridge_part_up telegram; then good bridge-part-with-reused-pid-is-down; else bad bridge-part-with-reused-pid-is-down; fi
  rm -f "$t/run/wire-tg-bridge-telegram.pid"
  if ! BRIDGE_RUN_DIR="$t/run" bridge_part_up telegram; then good bridge-part-without-pid-file-is-down; else bad bridge-part-without-pid-file-is-down; fi

  # sync log: only error lines younger than the window count
  stamp() { date -d "@$1" +%Y-%m-%dT%H:%M:%S; }
  printf -- '-bash: */5: No such file or directory\n' > "$t/sync/log"; touch -d '9 days ago' "$t/sync/log"
  out=$(sync_error_count "$t/sync/log" "$now" 30)
  if [ "$out" = 0 ]; then good sync-old-shell-error-is-not-counted; else bad sync-old-shell-error-is-not-counted "$out"; fi
  { printf -- '-bash: */5: No such file or directory\n'
    printf '%s ERROR rule old: gone\n' "$(stamp $((now - 7200)))"
    printf '%s done: 3 directory users, 3 with Wire SSO accounts, 1 changes, 0 errors\n' "$(stamp $((now - 300)))"
  } > "$t/sync/log"
  out=$(sync_error_count "$t/sync/log" "$now" 30)
  if [ "$out" = 0 ]; then good sync-errors-before-the-window-are-not-counted; else bad sync-errors-before-the-window-are-not-counted "$out"; fi
  { printf '%s ERROR directory unreachable or rejected the key: x\n' "$(stamp $((now - 600)))"
    printf 'Traceback (most recent call last):\n'
  } >> "$t/sync/log"
  out=$(sync_error_count "$t/sync/log" "$now" 30)
  if [ "$out" = 2 ]; then good sync-recent-error-and-traceback-are-counted; else bad sync-recent-error-and-traceback-are-counted "$out"; fi
  out=$(sync_error_count "$t/sync/missing" "$now" 30)
  if [ "$out" = 0 ]; then good sync-missing-log-counts-zero; else bad sync-missing-log-counts-zero "$out"; fi

  # one whole light run on those files: incomplete backup, bridge half down, sync errors, no cluster answer
  printf '#!/bin/sh\n' > "$t/init"; chmod +x "$t/init"; : > "$t/sync/rules.toml"; echo '{}' > "$t/sync/state.json"
  out=$(KUBECONFIG=/dev/null WIRE_BACKUP_DIR="$t/backups" WIRE_TG_BRIDGE_INIT="$t/init" WIRE_TG_BRIDGE_RUN_DIR="$t/run" \
        WIRE_SYNC_CONFIG="$t/sync/rules.toml" WIRE_SYNC_LOG="$t/sync/log" WIRE_SYNC_STATE_DIR="$t/sync" mon light)
  if grep -q '"backup_ok":false' "$t/state/measure-light.json" && grep -q '"bridge_enabled":true,"bridge_ok":false' "$t/state/measure-light.json" \
      && grep -q '"sync_enabled":true,"sync_errors":2,' "$t/state/measure-light.json" \
      && python3 -I -c 'import json,sys; json.load(open(sys.argv[1]))' "$t/state/measure-light.json" \
      && grep -q 'backup FAIL' <<<"$out" && grep -q 'bridge FAIL' <<<"$out" && grep -q 'sync FAIL 2 recent errors' <<<"$out" \
      && grep -q 'ALERT FAIL bridge' <<<"$out"; then good light-run-fails-backup-bridge-and-sync
  else bad light-run-fails-backup-bridge-and-sync "$out"; fi
  # nothing installed: bridge and sync pass as not present
  out=$(KUBECONFIG=/dev/null WIRE_BACKUP_DIR="$t/backups" WIRE_TG_BRIDGE_INIT="$t/absent" WIRE_SYNC_CONFIG="$t/absent" mon light)
  if grep -q 'bridge PASS not installed' <<<"$out" && grep -q 'sync PASS not configured' <<<"$out" \
      && grep -q 'RECOVERED bridge' <<<"$out"; then good light-run-passes-bridge-and-sync-when-absent
  else bad light-run-passes-bridge-and-sync-when-absent "$out"; fi
  rm -rf "$t"
  return $rc
}

selftest_main() {   # run selftest and end with one "selftest: N passed, M failed" line
  local out rc ok bad
  out=$(selftest); rc=$?
  cat <<<"$out"
  ok=$(grep -c '^ok ' <<<"$out"); bad=$(grep -c '^FAIL ' <<<"$out")
  echo "selftest: $ok passed, $bad failed"
  [ "$rc" -eq 0 ] && [ "$bad" -eq 0 ]
}

# ---------------------------------------------------------------- --check-install
check_install() {
  local rc=0 ct m mode topic_len url_len mt now
  ok() { echo "PASS  $*"; }
  no() { echo "FAIL  $*"; rc=1; }
  ct=$(crontab -l 2>/dev/null || true)
  for m in light full e2e; do
    if grep -v '^[[:space:]]*#' <<<"$ct" | grep -qF "checks/monitor.sh $m"; then ok "cron line for monitor.sh $m"
    else no "cron line for monitor.sh $m missing (run bin/install-monitor.sh)"; fi
  done
  if [ ! -f "$NTFY_ENV" ]; then no "ntfy config missing ($NTFY_ENV; run bin/install-monitor.sh)"
  else
    mode=$(stat -c %a "$NTFY_ENV")
    [ "$mode" = 600 ] && ok "ntfy.env mode 600" || no "ntfy.env mode is $mode, expected 600"
    url_len=$(awk -F= '/^NTFY_URL=/{print length(substr($0,index($0,"=")+1))}' "$NTFY_ENV" | tail -n 1)
    topic_len=$(awk -F= '/^NTFY_TOPIC=/{print length(substr($0,index($0,"=")+1))}' "$NTFY_ENV" | tail -n 1)
    [ "${url_len:-0}" -gt 0 ] && ok "ntfy URL set" || no "NTFY_URL empty in ntfy.env"
    [ "${topic_len:-0}" -ge 32 ] && ok "ntfy topic length >= 32" || no "NTFY_TOPIC shorter than 32 characters"
    case "$(readlink -f "$NTFY_ENV")/" in
      "$(readlink -f "$REPO")"/*) no "ntfy.env lives inside the repo" ;;
      *) ok "ntfy.env outside the repo" ;;
    esac
  fi
  if [ ! -f "$MONITOR_STATE_DIR/status" ]; then no "status file missing (no monitor run yet)"
  else
    mt=$(stat -c %Y "$MONITOR_STATE_DIR/status"); now=$(date +%s)
    if [ $((now - mt)) -lt 1200 ]; then ok "status file is $((now - mt)) s old (< 1200 s)"
    else no "status file is $((now - mt)) s old (>= 1200 s): is cron running the monitor?"; fi
  fi
  return $rc
}

case "$MODE" in
  --selftest) selftest_main; exit $? ;;
  --check-install) check_install; exit $? ;;
  light|full|e2e) ;;
  *) echo "usage: ${0##*/} light|full|e2e|--selftest|--check-install" >&2; exit 2 ;;
esac

(umask 077; mkdir -p "$MONITOR_STATE_DIR"); chmod 700 "$MONITOR_STATE_DIR"
mkdir -p "$MONITOR_LOG_DIR"

# log cap: keep the last 2000 lines in place (same inode, so the cron append keeps working)
mlog="$MONITOR_LOG_DIR/monitor.log"
if [ -f "$mlog" ] && [ "$(stat -c %s "$mlog")" -gt 1048576 ]; then
  tmp=$(mktemp) && tail -n 2000 "$mlog" > "$tmp" && cat "$tmp" > "$mlog"; rm -f "$tmp"
fi

exec 9>"$MONITOR_STATE_DIR/lock.$MODE"
flock -n 9 || { log "previous $MODE run still active; skipped"; exit 0; }

# maintenance flag (upgrade exercise): younger than 6 h skips everything, older is ignored
flag="$MONITOR_STATE_DIR/maintenance"
if [ -e "$flag" ]; then
  if [ $(( $(date +%s) - $(stat -c %Y "$flag") )) -lt 21600 ]; then
    log "maintenance window active; checks skipped"
    [ -e "$MONITOR_STATE_DIR/status" ] && touch "$MONITOR_STATE_DIR/status"
    exit 0
  fi
  log "stale maintenance flag ignored"
fi

num() { [[ ${1:-} =~ ^[0-9]+$ ]] && echo "$1" || echo null; }
measure="$MONITOR_STATE_DIR/measure-$MODE.json"
last="$MONITOR_LOG_DIR/monitor-last-$MODE.log"

measure_light() {
  local used avail mem swt swf backup_dir d mt best="" best_dir="" backup_ok=null now p win
  local bridge_enabled=false bridge_ok=false sync_enabled=false sync_errors=null sync_age=null
  now=$(date +%s)
  read -r used avail < <(df -P -B1 / | awk 'NR==2{print $3, $4}')
  mem=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo 2>/dev/null)
  swt=$(awk '/^SwapTotal:/{print $2}' /proc/meminfo 2>/dev/null)
  swf=$(awk '/^SwapFree:/{print $2}' /proc/meminfo 2>/dev/null)
  backup_dir=${WIRE_BACKUP_DIR:-${BACKUP_DIR:-$HOME/wire-backups}}   # site.env BACKUP_DIR, as bin/wire-backup.sh
  for d in "$backup_dir"/20*; do   # completed backup: 20*, not .partial, holds MANIFEST.txt
    case "$d" in *.partial) continue ;; esac
    [ -f "$d/MANIFEST.txt" ] || continue
    mt=$(stat -c %Y "$d/MANIFEST.txt") && { [ -z "$best" ] || [ "$mt" -gt "$best" ]; } && { best=$mt; best_dir=$d; }
  done
  if [ -n "$best_dir" ]; then backup_complete "$best_dir" && backup_ok=true || backup_ok=false; fi
  if [ -x "$BRIDGE_INIT" ]; then
    bridge_enabled=true; bridge_ok=true
    for p in wire telegram; do bridge_part_up "$p" || bridge_ok=false; done
  fi
  win=${SYNC_ERROR_WINDOW_MIN:-30}; [[ $win =~ ^[0-9]{1,5}$ ]] || win=30
  if [ -f "$SYNC_CONFIG" ]; then
    sync_enabled=true
    sync_errors=$(sync_error_count "$SYNC_LOG" "$now" "$win")
    # seconds since the last completed sync run; -1 when none is recorded
    if mt=$(stat -c %Y "$SYNC_STATE" 2>/dev/null); then sync_age=$(( now > mt ? now - mt : 0 )); else sync_age=-1; fi
  fi
  # one cluster call; the answer is removed after the run
  (umask 077; timeout 60 kubectl --context "$KCTX" get pods -A -o json > "$MONITOR_STATE_DIR/pods.json" 2>/dev/null)
  local prc=$?
  {
    printf '{"disk_used_b":%s,"disk_avail_b":%s,"mem_avail_kb":%s,"swap_total_kb":%s,"swap_free_kb":%s' \
      "$(num "${used:-}")" "$(num "${avail:-}")" "$(num "$mem")" "$(num "$swt")" "$(num "$swf")"
    printf ',"backup_mtime":%s,"backup_ok":%s,"pods_rc":%s' "$(num "$best")" "$backup_ok" "$prc"
    printf ',"bridge_enabled":%s,"bridge_ok":%s' "$bridge_enabled" "$bridge_ok"
    printf ',"sync_enabled":%s,"sync_errors":%s,"sync_age_s":%s,"sync_window_min":%s}\n' \
      "$sync_enabled" "$(num "$sync_errors")" "$sync_age" "$win"
  } > "$measure"
}

measure_layers() {   # $1 layer list, $2 per-layer timeout seconds
  local l rc sep="" json="" failed="" keep tmp
  : > "$last"
  for l in $1; do
    if [[ ! $l =~ ^[a-z][a-z0-9-]{0,20}$ ]]; then log "layer $l: invalid name, skipped"; continue; fi
    if [ ! -f "$CHECK_DIR/check-$l.sh" ]; then log "layer $l: no check script, skipped"; continue; fi
    printf '== layer %s ==\n' "$l" >> "$last"
    (cd "$CHECK_DIR" && timeout "$2" bash "./check-$l.sh") >> "$last" 2>&1
    rc=$?
    log "layer $l: exit $rc"
    [ "$rc" -ne 0 ] && failed+="${failed:+ }$l"
    json+="$sep\"$l\":$rc"; sep=","
  done
  # The next run empties $last, and the next good run would take the reason for an alert with it:
  # keep the output of the latest run that had a failing layer (written beside it, then renamed).
  if [ -n "$failed" ]; then
    keep="$MONITOR_LOG_DIR/monitor-last-fail-$MODE.log"
    if tmp=$(mktemp "$keep.XXXXXX") &&
        { printf '# %s run of %(%Y-%m-%d %H:%M:%S)T; failed layers: %s\n' "$MODE" -1 "$failed"; cat "$last"; } > "$tmp" &&
        chmod --reference="$last" "$tmp" && mv -f "$tmp" "$keep"; then
      log "failing output kept in logs/monitor-last-fail-$MODE.log"
    else
      rm -f "${tmp:-}"; log "could not keep the failing output"
    fi
  fi
  printf '{"layers":{%s}}\n' "$json" > "$measure"
}

case "$MODE" in
  light) measure_light ;;
  full)  export SKIP_E2E=1   # the hourly run never logs in to Wire; the end-to-end tests run once a day
         measure_layers "${MONITOR_FULL_LAYERS-host tailscale k8s wire calls}" 900 ;;
  e2e)   unset SKIP_E2E
         measure_layers "${MONITOR_E2E_LAYERS-wire calls persistence}" 1800 ;;
esac

python3 -I "$HERE/monitor_state.py" run --mode "$MODE" --measure "$measure" 2>&1 | prefix
rc=${PIPESTATUS[0]}
rm -f "$MONITOR_STATE_DIR/pods.json"

marker="$MONITOR_STATE_DIR/monitor-error.alerted"
if [ "$rc" -ne 0 ]; then
  log "monitor error (exit $rc)"
  if [ ! -e "$marker" ] || [ $(( $(date +%s) - $(stat -c %Y "$marker") )) -ge 86400 ]; then
    if printf 'monitor run failed; see logs/monitor.log on the host\n' |
        ${MONITOR_NOTIFY_CMD:-$HERE/notify.sh} "wire-monitor: monitor error" high warning >/dev/null 2>&1; then
      touch "$marker"
    else log "monitor error alert could not be delivered"; fi
  fi
else
  rm -f "$marker"
fi
exit "$rc"
