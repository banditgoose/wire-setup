#!/bin/bash
# Host INPUT firewall (nft `table inet hostfw`) with an automatic safety revert. Run as root in a TTY
# from the repo root (SysV init hosts; on systemd hosts adapt the boot persistence):
#   sudo lib/hostfw/hostfw-apply.sh apply [SECONDS]   load the table now; it is deleted again
#                                                    after SECONDS (default 180) unless confirmed
#   (from a NEW ssh session: check you still get in, then)
#   sudo lib/hostfw/hostfw-apply.sh confirm           cancel the revert, install boot persistence
#   sudo lib/hostfw/hostfw-apply.sh revert            delete the table now (INPUT open again)
#   sudo lib/hostfw/hostfw-apply.sh uninstall         revert + remove init script/rc links
# Boot persistence = /etc/nftables.conf (this dir's copy, no `flush ruleset`) + /etc/init.d/hostfw (rcS).
# Before-state (nft ruleset, iptables-save, listeners) is saved to /var/backups/hostfw/<time>/.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RULES=$HERE/nftables.conf
INIT=$HERE/hostfw.init
BK=/var/backups/hostfw
PIDF=/run/hostfw-revert.pid
TOK=/run/hostfw-revert.token
MARK=hostfw-safety-revert
PATH=/usr/sbin:/usr/bin:/sbin:/bin
die() { echo "hostfw: ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root (sudo)"

# The timer only deletes the table if the token it was started with is still in $TOK. confirm/revert
# remove the token, so a timer that was not (or could not be) killed is a no-op: no race on PIDs.
cancel_timer() {
  rm -f "$TOK"
  local p; p=$(cat "$PIDF" 2>/dev/null) || true
  if [ -n "$p" ] && tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -F "$MARK" >/dev/null; then
    kill -- -"$p" 2>/dev/null || kill "$p" 2>/dev/null || true; echo "safety revert (pid $p) cancelled"; fi
  rm -f "$PIDF"
}

case ${1:-} in
apply)
  secs=${2:-180}; [[ $secs =~ ^[0-9]+$ ]] && [ "$secs" -ge 30 ] || die "SECONDS must be an integer >= 30"
  [ -e "$TOK" ] && die "a safety revert is already pending ($TOK): confirm or revert first"
  nft -c -f "$RULES" || die "syntax check failed for $RULES"
  ip link show tailscale0 >/dev/null 2>&1 || die "tailscale0 missing: refusing (tailnet access would rely on SSH only)"
  ss -Htln 'sport = :22' | grep . >/dev/null || die "sshd is not listening on :22: refusing"
  ip -br link | awk '{print $1}' | grep -E '^br-' >/dev/null || echo "WARN: no br-* bridge up (is minikube running?)"
  d=$BK/$(date +%Y%m%d-%H%M%S); mkdir -p "$d"; chmod 700 "$BK" "$d"
  nft list ruleset > "$d/nft-ruleset.before"
  iptables-save > "$d/iptables-save.before" 2>/dev/null || true
  ip6tables-save > "$d/ip6tables-save.before" 2>/dev/null || true
  ss -tulnp > "$d/listeners.before"; ip -br a > "$d/ip-a.before"
  echo "before-state saved in $d"
  nft -f "$RULES"
  # Detached from this session (setsid, own process group), so a dropped ssh session cannot stop it.
  token=$(date +%s%N)-$$; echo "$token" > "$TOK"
  setsid sh -c 'sleep "$1"; [ "$(cat "$3" 2>/dev/null)" = "$2" ] || exit 0
    nft delete table inet hostfw 2>/dev/null; echo "reverted $(date -Is)" > /run/hostfw.state
    logger -t hostfw "safety revert: table inet hostfw deleted (not confirmed)"; rm -f "$3" "$4"' \
    "$MARK" "$secs" "$token" "$TOK" "$PIDF" </dev/null >/dev/null 2>&1 &
  echo $! > "$PIDF"
  nft list table inet hostfw | tee "$d/hostfw.after"
  cat <<EOF

hostfw LOADED. It reverts automatically in ${secs}s (pid $(cat "$PIDF")).
Now, from a NEW session (this one survives anyway via ct established):
  - ssh into the host over LAN and over tailnet; open the Wire web app
  - checks/run-all.sh (as WIRE_USER, from the repo root)
Then: sudo $0 confirm      (or let it expire / sudo $0 revert)
EOF
  ;;
confirm)
  nft list table inet hostfw >/dev/null 2>&1 || die "table inet hostfw is not loaded (already reverted?): run apply again"
  cancel_timer
  mkdir -p "$BK"; chmod 700 "$BK"
  [ -f /etc/nftables.conf ] && ! cmp -s /etc/nftables.conf "$RULES" && cp -p /etc/nftables.conf "$BK/nftables.conf.orig-$(date +%Y%m%d-%H%M%S)"
  install -m 0644 -o root -g root "$RULES" /etc/nftables.conf
  install -m 0755 -o root -g root "$INIT" /etc/init.d/hostfw
  update-rc.d hostfw defaults
  /etc/init.d/hostfw reload   # reload from the installed copy, writes /run/hostfw.state
  ls -l /etc/rcS.d/ | grep -E 'hostfw|networking|docker|tailscaled' || true
  ls -l /etc/rc2.d/ | grep -E 'docker|tailscaled' || true
  echo "hostfw confirmed and installed for boot."
  ;;
revert)
  cancel_timer
  nft delete table inet hostfw 2>/dev/null && echo "table inet hostfw deleted" || echo "table inet hostfw was not loaded"
  echo "reverted $(date -Is)" > /run/hostfw.state; chmod 644 /run/hostfw.state
  ;;
uninstall)
  "$0" revert
  update-rc.d -f hostfw remove || true
  rm -f /etc/init.d/hostfw
  echo "init script removed; /etc/nftables.conf left in place (inert without the init script; originals in $BK)"
  ;;
*) sed -n '2,10p' "$0"; exit 2 ;;
esac
