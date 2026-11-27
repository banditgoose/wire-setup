# Shared helpers for checks/*.sh. Source me.
. "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
# Optional site.env keys (empty = Tailscale SaaS with Tailscale Services, the documented setup):
#   HS_URL    headscale server_url; set = headscale mode (no Tailscale Services, no CertDomains)
#   TLS_ADDR  host:port where TLS for the Wire names is terminated, for the served-certificate check
: "${HS_URL:=}" "${TLS_ADDR:=}"
export HS_URL TLS_ADDR
PASS=0; FAIL=0; WARN=0
_c() { [ -t 1 ] && printf '\033[%sm' "$1"; }
pass() { PASS=$((PASS+1)); printf '%sPASS%s  %s\n' "$(_c 32)" "$(_c 0)" "$*"; }
fail() { FAIL=$((FAIL+1)); printf '%sFAIL%s  %s\n' "$(_c 31)" "$(_c 0)" "$*"; }
warn() { WARN=$((WARN+1)); printf '%sWARN%s  %s\n' "$(_c 33)" "$(_c 0)" "$*"; }
section() { printf '\n== %s ==\n' "$*"; }
# check "description" command...   -> pass if command exits 0
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then pass "$d"; else fail "$d"; fi; }
summary() { printf '\n%s: %d passed, %d failed, %d warnings\n' "${0##*/}" "$PASS" "$FAIL" "$WARN"; [ "$FAIL" -eq 0 ]; }
kc() { $K "$@"; }
enabled_at_boot() { ls /etc/rc2.d/S??"$1" >/dev/null 2>&1 || systemctl is-enabled "$1" >/dev/null 2>&1; }
