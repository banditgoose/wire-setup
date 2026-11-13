#!/bin/bash
# Install minikube, kubectl, helm (pinned to what Wire's wiab-demo uses, checksums verified) into
# ~/.local/bin, plus a Python venv with Ansible for generating Wire's Helm values and secrets.
# Usage (as WIRE_USER): bin/install-tools.sh
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
BIN="$HOME/.local/bin"; mkdir -p "$BIN"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
cd "$TMP"

MINIKUBE_VERSION=v1.35.0     # ansible/inventory/demo/host.yml
KUBECTL_VERSION=v1.28.2      # = kubernetes_version there
HELM_VERSION=v3.15.0
HELM_SHA256=a74747ac40777b86d3ff6f1be201504bba65ca46cd68b5fe25d3c394d0dcf745  # from host.yml

echo "== minikube $MINIKUBE_VERSION"
curl -fsSLO "https://github.com/kubernetes/minikube/releases/download/$MINIKUBE_VERSION/minikube-linux-amd64"
curl -fsSLO "https://github.com/kubernetes/minikube/releases/download/$MINIKUBE_VERSION/minikube-linux-amd64.sha256"
echo "$(cat minikube-linux-amd64.sha256)  minikube-linux-amd64" | sha256sum -c -
install -m 0755 minikube-linux-amd64 "$BIN/minikube"

echo "== kubectl $KUBECTL_VERSION"
curl -fsSLO "https://dl.k8s.io/release/$KUBECTL_VERSION/bin/linux/amd64/kubectl"
curl -fsSLO "https://dl.k8s.io/release/$KUBECTL_VERSION/bin/linux/amd64/kubectl.sha256"
echo "$(cat kubectl.sha256)  kubectl" | sha256sum -c -
install -m 0755 kubectl "$BIN/kubectl"

echo "== helm $HELM_VERSION"
curl -fsSLO "https://get.helm.sh/helm-$HELM_VERSION-linux-amd64.tar.gz"
echo "$HELM_SHA256  helm-$HELM_VERSION-linux-amd64.tar.gz" | sha256sum -c -
tar -xzf "helm-$HELM_VERSION-linux-amd64.tar.gz" linux-amd64/helm
install -m 0755 linux-amd64/helm "$BIN/helm"

"$BIN/minikube" version --short
"$BIN/kubectl" version --client=true 2>/dev/null | head -1
"$BIN/helm" version --short

echo "== Ansible venv $VENV"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q 'ansible-core==2.16.3' 'kubernetes>=29,<32' PyYAML
"$VENV/bin/ansible-galaxy" collection install -q 'kubernetes.core:==3.2.0'
"$VENV/bin/ansible" --version | head -1
