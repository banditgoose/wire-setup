#!/bin/bash
# Host: daemons, boot config, resources, kernel settings.
. "$(dirname "$0")/lib.sh"
section "Host"
check "tailscaled running"               pgrep -x tailscaled
check "docker daemon running"            pgrep -x dockerd
check "docker usable by $(id -un)"       docker info
check "tailscaled enabled at boot"       enabled_at_boot tailscaled
check "docker enabled at boot"           enabled_at_boot docker
mem=$(awk '/MemTotal/{print int($2/1024/1024)}' /proc/meminfo)
[ "$mem" -ge 11 ] && pass "RAM ${mem} GiB (>= 11)" || fail "RAM ${mem} GiB (< 11)"
[ "$(nproc)" -ge 4 ] && pass "vCPU $(nproc) (>= 4)" || fail "vCPU $(nproc) (< 4)"
free_gb=$(df -BG --output=avail "$WIRE_DATA" | tail -1 | tr -dc 0-9)
[ "$free_gb" -ge 20 ] && pass "free under $WIRE_DATA: ${free_gb}G (>= 20G)" || fail "free under $WIRE_DATA: ${free_gb}G (< 20G)"
swapon --show=NAME --noheadings | grep -q . && pass "swap active" || warn "no swap"
[ "$(sysctl -n vm.swappiness)" -le 10 ] && pass "vm.swappiness <= 10" || fail "vm.swappiness = $(sysctl -n vm.swappiness)"
[ "$(sysctl -n net.ipv4.ip_forward)" = 1 ] && pass "ip_forward = 1" || fail "ip_forward != 1"
[ "$(sysctl -n vm.max_map_count)" -ge 262144 ] && pass "vm.max_map_count >= 262144" || fail "vm.max_map_count too low"
wa=$(vmstat 5 2 | tail -1 | awk '{print $16}')
[ "${wa:-0}" -lt 20 ] && pass "I/O wait ${wa}% (< 20)" || warn "I/O wait ${wa}%: slow disk (see OPERATIONS.md, Performance)"
summary
