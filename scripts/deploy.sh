#!/usr/bin/env bash
# Deploy one image tag on this server and roll back automatically if it is not healthy.
#
# Usage: deploy.sh [--skip-bundle-check] <tag>      tag = sha-<7 hex> or vX.Y.Z
#
# Exit codes (the CI workflow turns them into notifications):
#   0  new version is live and passed the smoke tests
#   2  stopped before switching; nothing changed (bad config, image missing, lock held)
#   3  new version failed; the previous version is running again and passed the smoke tests
#   4  new version failed and the rollback failed or was impossible; manual action needed
#   5  stopped before switching: the release changes the deploy bundle and needs a review
#   6  stopped before switching: documents are still being processed
#  64  wrong usage
set -euo pipefail
# shellcheck source=scripts/deploy-common.sh
source "$(dirname "$0")/deploy-common.sh"

WAIT_TIMEOUT=${DEPLOY_WAIT_TIMEOUT:-600}  # seconds for all containers to become healthy
BUSY_TIMEOUT=${DEPLOY_BUSY_TIMEOUT:-600}  # seconds to wait for running document jobs
KEEP_TAGS=5                               # image versions kept on the server

skip_bundle_check=0
if [[ ${1:-} == --skip-bundle-check ]]; then
  skip_bundle_check=1
  shift
fi
TAG=${1:-}
if [[ $# -ne 1 || ! $TAG =~ $TAG_PATTERN ]]; then
  echo "Usage: deploy.sh [--skip-bundle-check] <sha-xxxxxxx|vX.Y.Z>" >&2
  exit 64
fi

# Only one deploy at a time on this server, even when started by hand.
# flock (Linux) frees the lock by itself if the script dies; mkdir is the fallback elsewhere.
exec 9>"$STATE_DIR/deploy.lock"
if command -v flock >/dev/null; then
  locked() { flock -n 9; }
else
  locked() { mkdir "$STATE_DIR/deploy.lock.d" 2>/dev/null && trap 'rmdir "$STATE_DIR/deploy.lock.d"' EXIT; }
fi
if ! locked; then
  say "Another deploy is running. Stopped, nothing changed."
  exit 2
fi

github() {
  curl -fsS --max-time 20 -H 'Accept: application/vnd.github+json' "https://api.github.com/repos/$REPO/$1" 2>>"$LOG_FILE"
}

# The bundle (Compose files and these scripts) is installed by hand after a review.
# CI may only choose the image version. A release whose bundle differs is not deployed,
# unless it is older than the installed bundle (rollback to an earlier release).
check_bundle() {
  local target installed file changed=0 status
  target=$(github "commits/${TAG#sha-}" | jq -r .sha) || return 2
  [[ $target =~ ^[0-9a-f]{40}$ ]] || return 2
  if [[ $TAG == sha-* && $target != "${TAG#sha-}"* ]]; then
    return 2
  fi
  installed=$(cat "$BUNDLE_DIR/.revision" 2>/dev/null) || return 2
  note "bundle check: target $target, installed $installed"
  [[ $target == "$installed" ]] && return 0
  while IFS= read -r file; do
    if ! curl -fsS --max-time 20 "https://raw.githubusercontent.com/$REPO/$target/$file" 2>>"$LOG_FILE" |
      cmp -s - "$BUNDLE_DIR/$file"; then
      note "bundle check: $file differs at $target"
      changed=1
    fi
  done < <(cd "$BUNDLE_DIR" && find . -type f ! -name .revision | sed 's|^\./||' | sort)
  ((changed == 0)) && return 0
  status=$(github "compare/$installed...$target" | jq -r .status) || return 2
  [[ $status == behind ]] && return 0
  return 5
}

# Refuse configurations that would weaken the server: ports beyond loopback, host
# networking or privileged containers. compose.override.yaml is part of this check.
check_config() {
  IMAGE_TAG=$TAG compose config --format json | jq -e '
    ([.services[] | (.ports // [])[] | select(.published != null)
      | select(.host_ip != "127.0.0.1" and .host_ip != "::1")] | length == 0)
    and ([.services[] | select(.privileged == true or .network_mode == "host"
      or .pid == "host" or .ipc == "host")] | length == 0)' >/dev/null
}

# Wait while uploads or OCR jobs are queued or running; their queue lives in memory.
wait_until_idle() {
  local deadline=$((SECONDS + BUSY_TIMEOUT)) response busy
  [[ -n $(compose ps -q backend 2>/dev/null) ]] || return 0
  resolve_identity
  while :; do
    response=$(api "$ADMIN_LOGIN" /tasks)
    if [[ $(status_of "$response") != 200 ]]; then
      note "task list returned HTTP $(status_of "$response")"
      say "Note: job status not available, continuing."
      return 0
    fi
    busy=$(body_of "$response" |
      jq '[.[] | objects | select(.status == "queued" or .status == "processing")] | length')
    ((busy == 0)) && return 0
    if ((SECONDS >= deadline)); then
      return 6
    fi
    say "Waiting for $busy document job(s) to finish ..."
    sleep 15
  done
}

# Keep the last KEEP_TAGS deployed versions, remove older images of this app.
prune_images() {
  local keep image
  keep=$(awk '{line[NR] = $0} END {for (i = NR; i > 0; i--) print line[i]}' "$STATE_DIR/deployed-tags" |
    awk '!seen[$0]++' | sed -n "1,${KEEP_TAGS}p")
  while IFS= read -r image; do
    if ! grep -Fxq "${image##*:}" <<<"$keep"; then
      quiet docker image rm "$image" || note "could not remove $image (still in use?)"
    fi
  done < <(docker image ls --format '{{.Repository}}:{{.Tag}}' | grep "^$IMAGE_PREFIX-" || true)
}

say "Deploying $TAG."

# 1. Preflight. Nothing has changed on the server until this block has passed.
if ((skip_bundle_check == 0)); then
  bundle_status=0
  check_bundle || bundle_status=$?
  case $bundle_status in
    0) say "ok: deploy bundle matches $TAG" ;;
    5) say "Stopped: $TAG changes the deploy bundle. Review and install it on the server first."
       exit 5 ;;
    *) say "Stopped: revision of $TAG not found on GitHub. Nothing changed."
       exit 2 ;;
  esac
fi
if ! IMAGE_TAG=$TAG quiet compose config --quiet || ! check_config; then
  say "Stopped: Compose configuration invalid or not allowed. Nothing changed."
  exit 2
fi
say "ok: Compose configuration including local settings"
if ! IMAGE_TAG=$TAG quiet compose pull --policy missing --quiet; then
  say "Stopped: images for $TAG not available. Nothing changed."
  exit 2
fi
say "ok: images for $TAG available"
if ! wait_until_idle; then
  say "Stopped: documents are still being processed. Nothing changed, deploy again later."
  exit 6
fi

# 2. Remember what is running now, so we can go back to it.
previous=$(running_tag)
printf '%s\n' "$previous" >"$STATE_DIR/previous-tag"
say "Running version: ${previous:-unknown}"

# 3. Switch and verify.
if IMAGE_TAG=$TAG quiet compose up -d --wait --wait-timeout "$WAIT_TIMEOUT" &&
  "$SCRIPT_DIR/smoke-test.sh"; then
  printf '%s\n' "$TAG" >>"$STATE_DIR/deployed-tags"
  prune_images
  say "Deploy of $TAG succeeded."
  exit 0
fi

# 4. Roll back to the remembered version.
say "New version $TAG is not healthy."
if [[ -z $previous || $previous == "$TAG" ]]; then
  say "NO ROLLBACK POSSIBLE: no previous version known. Manual action needed."
  exit 4
fi
if "$SCRIPT_DIR/rollback.sh" "$previous"; then
  exit 3
fi
exit 4
