#!/bin/bash
# Download Wire's release bundle (charts, values templates, ~60 container images; 8.2 GB download,
# ~28 GB extracted) and Wire's deployment repo at the pinned commit.
# The bundle is streamed straight into tar, so the .tgz never lands on disk. 30-90 min.
# Usage (as WIRE_USER): bin/fetch-wire.sh
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
URL=https://s3-eu-west-1.amazonaws.com/public.wire.com/artifacts/$WIRE_ARTIFACT.tgz

free_gb=$(df -BG --output=avail "$WIRE_DATA" | tail -1 | tr -dc 0-9)
[ "$free_gb" -ge 40 ] || die "only ${free_gb}G free under $WIRE_DATA, need >= 40G"

if [ -d "$WSD/.git" ]; then log "wire-server-deploy present"
else
  log "cloning wire-server-deploy @ $WSD_COMMIT"
  git clone -q https://github.com/wireapp/wire-server-deploy.git "$WSD"
fi
git -C "$WSD" -c advice.detachedHead=false checkout -q "$WSD_COMMIT"

if [ -f "$ARTIFACT_DIR/.complete" ]; then log "release bundle already extracted"
else
  log "downloading + extracting $URL"
  rm -rf "$ARTIFACT_DIR"; mkdir -p "$ARTIFACT_DIR"
  curl -fL --retry 5 --retry-delay 10 "$URL" | tar -xz -C "$ARTIFACT_DIR"
  for d in charts values containers-helm.tar; do [ -e "$ARTIFACT_DIR/$d" ] || die "bundle has no $d"; done
  touch "$ARTIFACT_DIR/.complete"
fi
du -sh "$ARTIFACT_DIR"
log "done"
