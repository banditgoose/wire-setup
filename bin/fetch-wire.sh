#!/bin/bash
# Get Wire's release bundle and Wire's deployment repo at the pinned commit (site.env WIRE_ARTIFACT, WSD_COMMIT).
# The bundle (8.2 GB) is streamed in one pass (lib/fetch-load-release.py): charts and values templates
# go to WIRE_DATA/artifact (~20 MB), the ~60 images go straight into the cluster node (the calling
# images into the host's docker). Neither the .tgz nor its image tar lands on disk. 1-2 h, disk-bound.
# Needs the cluster running (bin/create-cluster.sh). Images already present are skipped, so for an
# upgrade (OPERATIONS.md) this only loads what changed, while Wire keeps running.
# Usage (as WIRE_USER): bin/fetch-wire.sh
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
URL=https://s3-eu-west-1.amazonaws.com/public.wire.com/artifacts/$WIRE_ARTIFACT.tgz
NODE=$MK_PROFILE                         # minikube names the node container after the profile
docker inspect -f '{{.State.Running}}' "$NODE" 2>/dev/null | grep -qx true \
  || die "cluster node $NODE not running: run bin/create-cluster.sh (or minikube start -p $MK_PROFILE)"

root=$(docker info --format '{{.DockerRootDir}}')
free_gb=$(df -BG --output=avail "$root" | tail -1 | tr -dc 0-9)
[ "$free_gb" -ge 30 ] || die "only ${free_gb}G free for docker ($root), need >= 30G for the images"

if [ -d "$WSD/.git" ]; then log "wire-server-deploy present"
else
  log "cloning wire-server-deploy"
  git clone -q https://github.com/wireapp/wire-server-deploy.git "$WSD"
fi
git -C "$WSD" cat-file -e "$WSD_COMMIT^{commit}" 2>/dev/null || { log "fetching wire-server-deploy"; git -C "$WSD" fetch -q origin; }
git -C "$WSD" -c advice.detachedHead=false checkout -q "$WSD_COMMIT"
log "wire-server-deploy @ $WSD_COMMIT"

# .complete holds the artifact name, so a bundle from an older WIRE_ARTIFACT gets replaced.
if [ "$(cat "$ARTIFACT_DIR/.complete" 2>/dev/null)" = "$WIRE_ARTIFACT" ]; then
  log "release bundle $WIRE_ARTIFACT already fetched and loaded"
else
  log "streaming $URL (charts/values -> $ARTIFACT_DIR, images -> node $NODE)"
  if [ -d "$ARTIFACT_DIR/values" ]; then   # keep the previous templates (small) for bin/upgrade-wire.sh's diff
    rm -rf "$ARTIFACT_DIR.prev"; mkdir -p "$ARTIFACT_DIR.prev"
    cp -a "$ARTIFACT_DIR/values" "$ARTIFACT_DIR.prev/"
    cp "$ARTIFACT_DIR/.complete" "$ARTIFACT_DIR.prev/" 2>/dev/null || true
  fi
  rm -rf "$ARTIFACT_DIR"; mkdir -p "$ARTIFACT_DIR"
  python3 -I "$REPO/lib/fetch-load-release.py" "$URL" "$ARTIFACT_DIR" "$NODE" \
    || die "fetch/load failed; re-run it (images already loaded are skipped, the download restarts)"
  echo "$WIRE_ARTIFACT" > "$ARTIFACT_DIR/.complete"
fi
du -sh "$ARTIFACT_DIR"
log "done"
