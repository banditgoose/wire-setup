#!/bin/bash
# Create the single-node Kubernetes cluster (minikube, docker driver) and load Wire's images into it.
# Image import is disk-bound: about 1-2 h on a slow virtual disk.
# Usage (as WIRE_USER): bin/create-cluster.sh
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
docker info >/dev/null 2>&1 || die "docker not usable: is $WIRE_USER in group docker (log out/in)?"

if minikube status -p "$MK_PROFILE" >/dev/null 2>&1; then log "cluster $MK_PROFILE exists"
else
  log "creating cluster $MK_PROFILE"
  # Kubernetes version and pod CIDR as in Wire's wiab-demo; own docker network so NODE_IP is fixed.
  minikube start -p "$MK_PROFILE" --driver=docker --container-runtime=containerd \
    --kubernetes-version=v1.28.2 --cpus="$MK_CPUS" --memory="$MK_MEMORY_MB" --disk-size=20000mb \
    --network="minikube-$MK_PROFILE" --subnet="$MK_SUBNET" \
    --extra-config=kubeadm.pod-network-cidr=10.233.0.0/16
fi
ip=$(minikube ip -p "$MK_PROFILE")
[ "$ip" = "$NODE_IP" ] || die "node IP is $ip, site.env says NODE_IP=$NODE_IP"
$K get nodes

log "loading images into the node (skips monitoring, cert-manager, LDAP and calling images)"
python3 -I "$REPO/lib/load-images.py" "$ARTIFACT_DIR/containers-helm.tar" "$MK_PROFILE"
