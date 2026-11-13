#!/bin/bash
# Start Wire at boot and stop it cleanly at shutdown: installs /etc/init.d/wire-cluster.
# On systemd hosts the SysV script is picked up by systemd's sysv generator.
# Usage: sudo bin/install-boot.sh
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_root
printf 'WIRE_USER=%s\nWIRE_REPO=%s\n' "$WIRE_USER" "$REPO" > /etc/default/wire-tailnet
install -m 0755 "$REPO/lib/init/wire-cluster.init" /etc/init.d/wire-cluster
update-rc.d wire-cluster defaults
[ -d /run/systemd/system ] && systemctl daemon-reload
echo "installed; log: /var/log/wire-cluster.log"
