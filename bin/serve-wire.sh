#!/bin/bash
# Publish Wire on the tailnet: each Tailscale Service terminates TLS (Tailscale certificate) and
# forwards plain HTTP to the ingress on the cluster node. tailscaled keeps this config across reboots.
# The services must already exist in the admin console and be approved for this node (DEPLOY.md step 3).
#   sudo bin/serve-wire.sh              # the 6 Wire services
#   sudo WITH_SFTD=1 bin/serve-wire.sh  # + svc:sftd (group calls)
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_root
for s in $SERVICES ${WITH_SFTD:+sftd}; do
  tailscale serve --service="svc:$s" --https=443 "$INGRESS" | head -1
done
tailscale serve status
