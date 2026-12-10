#!/usr/bin/env bash
# Start an earlier image tag again and verify it with the smoke tests.
# deploy.sh calls this with the tag that ran before a failed deploy. By hand, run it
# without an argument to return to the version deployed before the current one.
#
# Usage: rollback.sh [tag]        exit 0 = the earlier version runs and is healthy
set -euo pipefail
# shellcheck source=scripts/deploy-common.sh
source "$(dirname "$0")/deploy-common.sh"

WAIT_TIMEOUT=${DEPLOY_WAIT_TIMEOUT:-600}

TAG=${1:-}
if [[ -z $TAG ]]; then
  # Second-to-last distinct entry of the deploy history.
  TAG=$(awk '{line[NR] = $0} END {for (i = NR; i > 0; i--) print line[i]}' "$STATE_DIR/deployed-tags" |
    awk '!seen[$0]++' | sed -n 2p)
fi
if [[ ! $TAG =~ $TAG_PATTERN ]]; then
  echo "Usage: rollback.sh [sha-xxxxxxx|vX.Y.Z]  (no earlier version found)" >&2
  exit 64
fi

say "Rolling back to $TAG ..."
if IMAGE_TAG=$TAG quiet compose up -d --wait --wait-timeout "$WAIT_TIMEOUT" &&
  "$SCRIPT_DIR/smoke-test.sh"; then
  printf '%s\n' "$TAG" >>"$STATE_DIR/deployed-tags"
  say "Rollback to $TAG succeeded."
  exit 0
fi
say "ROLLBACK TO $TAG FAILED. Manual action needed."
exit 1
