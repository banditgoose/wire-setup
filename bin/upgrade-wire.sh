#!/bin/bash
# Upgrade a running deployment to the release pinned in site.env (OPERATIONS.md "Upgrading Wire").
# Before: bin/wire-backup.sh --label before-<version>; new WIRE_ARTIFACT/WSD_COMMIT in site.env;
#         bin/fetch-wire.sh (loads the new images while Wire keeps running).
# This script: swap in the new bundle's charts (old ones kept in $WIRE_DATA/deploy/charts.<old artifact>),
# keep values + secrets, then bin/deploy-wire.sh (overrides, helm upgrade of every chart with
# --reset-values, wire-server migrations, ordered restart). Downtime ~10-60 min, mostly migrations.
# After: sudo bin/install-calls.sh coturn|sftd (new calling images), checks/run-all.sh.
# Usage (as WIRE_USER): bin/upgrade-wire.sh [--templates-checked]
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
need_user
[ "$(cat "$ARTIFACT_DIR/.complete" 2>/dev/null)" = "$WIRE_ARTIFACT" ] \
  || die "bundle $WIRE_ARTIFACT not fetched: run bin/fetch-wire.sh first"
[ -d "$DEPLOY/charts" ] && [ -f "$DEPLOY/values/wire-server/secrets.yaml" ] \
  || die "no existing deployment in $DEPLOY: this is for upgrades, use bin/deploy-wire.sh"
ls -d "$BACKUP_DIR/$(date +%Y%m%d)"-??????-* >/dev/null 2>&1 \
  || log "WARNING: no labelled backup from today in $BACKUP_DIR (bin/wire-backup.sh --label before-upgrade)"

# Wire's playbooks generate values only once, so keys that are new in this release's values templates
# must be merged by hand. Compare the previous bundle's templates (kept by bin/fetch-wire.sh) with these.
if [ -d "$ARTIFACT_DIR.prev/values" ]; then
  if diff -r "$ARTIFACT_DIR.prev/values" "$ARTIFACT_DIR/values" >/dev/null; then
    prev=$(cat "$ARTIFACT_DIR.prev/.complete" 2>/dev/null || true)
    log "values templates unchanged since ${prev:-the previous bundle}"
  elif [ "${1:-}" != --templates-checked ]; then
    diff -ru "$ARTIFACT_DIR.prev/values" "$ARTIFACT_DIR/values" || true
    die "values templates changed (diff above): merge what applies into $DEPLOY/values, then re-run with --templates-checked"
  fi
else
  log "WARNING: previous values templates unknown: compare $ARTIFACT_DIR/values with $DEPLOY/values yourself"
fi
cur=$(cat "$DEPLOY/charts.artifact" 2>/dev/null || echo unknown)
if [ "$cur" = "$WIRE_ARTIFACT" ]; then
  log "charts already from $WIRE_ARTIFACT"
else
  old=$DEPLOY/charts.${cur#wire-server-deploy-static-demo-}
  [ -e "$old" ] && old=$old.$(date +%s)
  log "charts: $cur -> $WIRE_ARTIFACT (old charts kept in $old)"
  mv "$DEPLOY/charts" "$old"
  cp -a "$ARTIFACT_DIR/charts" "$DEPLOY/"
  echo "$WIRE_ARTIFACT" > "$DEPLOY/charts.artifact"
fi
"$REPO/bin/deploy-wire.sh"
log "done. Next: sudo bin/install-calls.sh coturn (or sftd), then checks/run-all.sh"
