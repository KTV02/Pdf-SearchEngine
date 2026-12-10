#!/usr/bin/env bash
# Forced command for the CI deploy key (see docs/deployment.md). The key can run exactly
# one thing: "deploy <tag>". No shell, no file transfer, no other arguments.
set -euo pipefail
# shellcheck source=scripts/deploy-common.sh
source "$(dirname "$0")/deploy-common.sh"

read -r -a request <<<"${SSH_ORIGINAL_COMMAND:-}"
if [[ ${#request[@]} -ne 2 || ${request[0]} != deploy || ! ${request[1]} =~ $TAG_PATTERN ]]; then
  note "ssh-gate: rejected request"
  echo "Not allowed. The only permitted command is: deploy <sha-xxxxxxx|vX.Y.Z>" >&2
  exit 64
fi
exec "$SCRIPT_DIR/deploy.sh" "${request[1]}"
