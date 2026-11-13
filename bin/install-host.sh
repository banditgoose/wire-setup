#!/bin/bash
# Host preparation (root). Debian 13 "trixie" or Devuan 6 "excalibur". Safe to re-run.
#   - Tailscale and Docker CE from their official apt repos
#   - SysV init scripts for tailscaled (Devuan only; Debian's packages ship systemd units)
#   - WIRE_USER in group docker
#   - kernel settings, 4 GiB swapfile, packages the other steps need
# Usage: sudo bin/install-host.sh
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_root
export DEBIAN_FRONTEND=noninteractive
step() { echo; echo "=== $* ==="; }
SYSTEMD=0; [ -d /run/systemd/system ] && SYSTEMD=1

step "Packages"
apt-get update
apt-get install -y ca-certificates curl gnupg git openssl python3 python3-venv jq conntrack socat

step "Tailscale (pkgs.tailscale.com)"
install -d -m 0755 /usr/share/keyrings
curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg
curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list

step "Docker CE (download.docker.com)"
install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian trixie stable" \
  > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y tailscale docker-ce docker-ce-cli containerd.io
install -d -m 0755 /etc/docker
[ -f /etc/docker/daemon.json ] || cat > /etc/docker/daemon.json <<'EOF'
{ "log-driver": "json-file", "log-opts": { "max-size": "50m", "max-file": "3" }, "live-restore": true }
EOF

if [ $SYSTEMD = 0 ]; then
  step "SysV init for tailscaled (no systemd)"
  install -m 0755 "$REPO/lib/init/tailscaled.init" /etc/init.d/tailscaled
  update-rc.d tailscaled defaults
  [ -x /etc/init.d/docker ] || die "docker-ce did not install /etc/init.d/docker"
  update-rc.d docker defaults
  service tailscaled restart || service tailscaled start
  service docker restart || service docker start
else
  systemctl enable --now tailscaled docker
fi

step "User $WIRE_USER"
id "$WIRE_USER" >/dev/null 2>&1 || adduser --disabled-password --gecos "Wire cluster" "$WIRE_USER"
usermod -aG docker "$WIRE_USER"
install -d -m 0700 -o "$WIRE_USER" -g "$WIRE_USER" "$WIRE_DATA"

step "Kernel settings"
cat > /etc/sysctl.d/90-wire-host.conf <<'EOF'
vm.swappiness = 10
vm.max_map_count = 1048576
fs.inotify.max_user_instances = 8192
fs.inotify.max_user_watches = 524288
fs.file-max = 2097152
net.ipv4.ip_forward = 1
EOF
sysctl --system >/dev/null

step "Swap"
if ! swapon --show=NAME --noheadings | grep -q .; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
swapon --show

step "Done"
docker version --format 'docker {{.Server.Version}}'
tailscale version | head -1
echo "Next: sudo tailscale up --advertise-tags=$TS_TAG   (then DEPLOY.md step 3)"
echo "$WIRE_USER must log out and in again to pick up group docker."
