# Sourced by every shell script. Loads site.env and defines derived paths and helpers.
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
if [ ! -r "$REPO/site.env" ]; then
  echo "missing $REPO/site.env: cp site.env.example site.env and edit it" >&2; exit 1
fi
set -a; . "$REPO/site.env"; set +a

WIRE_HOME=$(getent passwd "$WIRE_USER" | cut -d: -f6)
DEPLOY=$WIRE_DATA/deploy                  # charts/, values/ (incl. secrets), wire_vars/, inventory.yml
ARTIFACT_DIR=$WIRE_DATA/artifact          # release bundle: charts + values templates (images go to the node)
WSD=$WIRE_DATA/wire-server-deploy         # upstream repo (Ansible playbooks)
VENV=$WIRE_DATA/venv-ansible
INGRESS_HTTP_PORT=31772                   # set by Wire's ingress-nginx-controller chart
INGRESS=${INGRESS_URL:-http://$NODE_IP:$INGRESS_HTTP_PORT}   # INGRESS_URL (site.env or environment) overrides
SERVICES="nginz-https nginz-ssl webapp assets teams account"
export PATH="$WIRE_HOME/.local/bin:$PATH:/usr/sbin:/sbin"
K="kubectl --context $MK_PROFILE"
H="helm --kube-context $MK_PROFILE"

log() { echo "$(date '+%F %T') ${0##*/}: $*"; }
die() { log "ERROR: $*" >&2; exit 1; }
need_root() { [ "$(id -u)" = 0 ] || die "run as root (sudo)"; }
need_user() { [ "$(id -un)" = "$WIRE_USER" ] || die "run as $WIRE_USER, not $(id -un)"; }
