#!/bin/bash
# Install wire-monitor (OPERATIONS.md, Monitoring). Run as WIRE_USER; needs no root.
#   bin/install-monitor.sh --no-cron   config only: ~/.config/wire-monitor/ntfy.env and the state dir
#   bin/install-monitor.sh             config, then the three monitor lines in the user crontab
# The ntfy topic is a secret (anyone who knows it can read and post to it): it is generated once,
# stored with mode 600 outside the repo, and never printed. Existing files are never overwritten.
# The cron lines carry this repo's absolute path as it is at install time: re-run after moving the repo.
set -euo pipefail

CONF_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/wire-monitor
STATE_DIR=${MONITOR_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/wire-monitor}
NTFY_ENV=${NTFY_ENV:-$CONF_DIR/ntfy.env}

setup_config() {
  umask 077
  mkdir -p "$(dirname "$NTFY_ENV")" "$STATE_DIR"
  chmod 700 "$(dirname "$NTFY_ENV")" "$STATE_DIR"
  if [ -e "$NTFY_ENV" ]; then
    echo "ntfy config: $NTFY_ENV (already present, left unchanged; topic not shown; read it with: grep NTFY_TOPIC $NTFY_ENV)"
    return 0
  fi
  # 40 lowercase base32 characters (200 bits) from /dev/urandom
  local rnd
  rnd=$(head -c 64 /dev/urandom | base32 | tr -d '=\n' | tr 'A-Z' 'a-z' | cut -c1-40)
  [ "${#rnd}" -eq 40 ] || { echo "could not generate a topic" >&2; exit 1; }
  printf 'NTFY_URL=https://ntfy.sh\nNTFY_TOPIC=wire-%s\nNTFY_TOKEN=\n' "$rnd" > "$NTFY_ENV"
  chmod 600 "$NTFY_ENV"
  echo "ntfy config: $NTFY_ENV (topic not shown; read it with: grep NTFY_TOPIC $NTFY_ENV)"
}

MARKER='# wire-monitor (see OPERATIONS.md, Monitoring)'
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# The path goes into the crontab unquoted (cron hands the line to sh): refuse anything that needs quoting.
case "$REPO" in *[!A-Za-z0-9_./-]*) echo "repo path '$REPO' has characters that are unsafe in a crontab line" >&2; exit 1 ;; esac

install_cron() {
  local cur rc backup keep new after
  cur=$(crontab -l 2>&1) && rc=0 || rc=$?
  if [ "$rc" -ne 0 ]; then
    case "$cur" in
      *"no crontab"*) cur="" ;;
      *) echo "cannot read the crontab: $cur" >&2; exit 1 ;;
    esac
  fi
  mkdir -p "$REPO/logs"
  backup="$REPO/logs/crontab.before-monitor.$(date +%Y%m%d-%H%M%S)"
  printf '%s\n' "$cur" > "$backup"
  # old lines minus any earlier monitor block (lines with checks/monitor.sh, and the marker)
  keep=$(printf '%s\n' "$cur" | grep -vF -e 'checks/monitor.sh' -e "$MARKER" || true)
  new=$(mktemp)
  {
    [ -n "$keep" ] && printf '%s\n' "$keep"
    printf '%s\n' "$MARKER"
    printf '%s %s/checks/monitor.sh light >> %s/logs/monitor.log 2>&1\n' '*/15 * * * *' "$REPO" "$REPO"
    printf '%s %s/checks/monitor.sh full >> %s/logs/monitor.log 2>&1\n' '7 * * * *' "$REPO" "$REPO"
    printf '%s %s/checks/monitor.sh e2e >> %s/logs/monitor.log 2>&1\n' '15 4 * * *' "$REPO" "$REPO"
  } > "$new"
  [ -s "$new" ] || { echo "refusing to install an empty crontab" >&2; rm -f "$new"; exit 1; }
  crontab "$new"
  rm -f "$new"
  # the non-monitor lines must be exactly the old ones, otherwise put the backup back
  after=$(crontab -l 2>/dev/null | grep -vF -e 'checks/monitor.sh' -e "$MARKER" || true)
  if [ "$after" != "$keep" ]; then
    echo "crontab check failed: restoring $backup" >&2
    if [ -n "$cur" ]; then crontab "$backup"; else crontab -r; fi
    exit 1
  fi
  echo "crontab: monitor lines installed (3); previous crontab saved to $backup"
}

case "${1:-}" in
  --no-cron) setup_config ;;
  "") setup_config; install_cron ;;
  *) echo "usage: $0 [--no-cron]" >&2; exit 2 ;;
esac
