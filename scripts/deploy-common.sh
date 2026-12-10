# shellcheck shell=bash disable=SC2034
# Shared helpers for deploy.sh, rollback.sh and smoke-test.sh. Source this file; do not run it.
#
# Layout of the deploy directory on the server (see docs/deployment.md):
#   .env               private settings, never in Git
#   compose.override.yaml  optional private Compose override for this server, never in Git
#   bundle/            reviewed copy of the Compose files and these scripts
#   state/             deployed tags and the detailed log (private, mode 700)
#
# Everything these scripts print may end up in a public CI log. Print only short, generic
# status lines with say(). Command output, logins, index names, paths and hosts go to the
# private log via quiet() or note().

REPO="KTV02/Pdf-SearchEngine"
IMAGE_PREFIX="ghcr.io/ktv02/pdf-searchengine"
TAG_PATTERN='^(sha-[0-9a-f]{7}|v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))$'

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BUNDLE_DIR=$(dirname "$SCRIPT_DIR")
# On the server the bundle sits inside the deploy directory. Elsewhere, set DEPLOY_DIR.
if [[ -z ${DEPLOY_DIR:-} && $(basename "$BUNDLE_DIR") == bundle ]]; then
  DEPLOY_DIR=$(dirname "$BUNDLE_DIR")
fi
: "${DEPLOY_DIR:?Set DEPLOY_DIR to the deploy directory}"
STATE_DIR="$DEPLOY_DIR/state"
LOG_FILE="$STATE_DIR/deploy.log"

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"

# Public status line, also kept in the private log.
say() {
  printf '%s\n' "$*"
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$LOG_FILE"
}

# Private detail line, only in the log.
note() {
  printf '%s   %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$LOG_FILE"
}

# Run a command and send all of its output to the private log.
quiet() {
  "$@" >>"$LOG_FILE" 2>&1
}

# Docker Compose with the release images and this server's private settings.
# IMAGE_TAG selects the version; commands that do not start containers can leave it unset.
# stdin is closed: "compose exec" would otherwise swallow the input of a surrounding loop.
compose() {
  local files=(-f "$BUNDLE_DIR/app/docker-compose.yml" -f "$BUNDLE_DIR/app/compose.release.yml")
  if [[ -f $DEPLOY_DIR/compose.override.yaml ]]; then
    files+=(-f "$DEPLOY_DIR/compose.override.yaml")
  fi
  IMAGE_TAG="${IMAGE_TAG:-none}" docker compose --project-directory "$DEPLOY_DIR" \
    --env-file "$DEPLOY_DIR/.env" "${files[@]}" "$@" </dev/null
}

# Tag of the backend image that is running right now, or nothing.
running_tag() {
  local id image
  id=$(compose ps -q backend 2>/dev/null | sed -n 1p) || true
  [[ -n $id ]] || return 0
  image=$(docker inspect --format '{{.Config.Image}}' "$id")
  if [[ $image == "$IMAGE_PREFIX-backend:"* ]]; then
    printf '%s\n' "${image##*:}"
  fi
}

backend_env() {
  compose exec -T backend printenv "$1" 2>/dev/null || true
}

# Call the backend API from inside its container, as a given login ("-" = no login).
# Prints the response body followed by a last line with the HTTP status.
api() {
  local login=$1 path=$2
  local headers=(-H "Host: $API_HOST")
  if [[ $login != - ]]; then
    headers+=(-H "Tailscale-User-Login: $login")
  fi
  compose exec -T backend curl -sS --max-time 10 -w '\n%{http_code}' "${headers[@]}" \
    "http://localhost:5050$path" 2>>"$LOG_FILE" || printf '\n000'
}

status_of() { printf '%s' "${1##*$'\n'}"; }
body_of() { printf '%s' "${1%$'\n'*}"; }

# Set API_HOST and ADMIN_LOGIN for the identity mode of the running backend.
#   single-user mode: requests from localhost act as the local admin
#   multi-user mode:  the trusted proxy sends the Tailscale login; we send it from loopback
resolve_identity() {
  local origins first
  if [[ $(backend_env LOCAL_SINGLE_USER_MODE) == true ]]; then
    API_HOST=localhost
    ADMIN_LOGIN=-
    return 0
  fi
  origins=$(backend_env PDFSEARCH_ALLOWED_ORIGINS)
  first=${origins%%,*}
  first=${first#*://}
  first=${first%%/*}
  API_HOST=${first%%:*}
  ADMIN_LOGIN=$(admin_logins | sed -n 1p)
}

# Admin logins from the bootstrap setting and from the access configuration.
admin_logins() {
  backend_env ADMIN_TAILSCALE_USERS | tr ',' '\n' | sed 's/^ *//; s/ *$//' | LC_ALL=C tr '[:upper:]' '[:lower:]' | grep -v '^$' || true
  access_config | jq -r '.users // {} | to_entries[] | select(.value.admin == true) | .key'
}

access_config() {
  compose exec -T backend sh -c 'cat "$ACCESS_CONFIG_PATH"' 2>>"$LOG_FILE" || echo '{}'
}
