#!/usr/bin/env bash
# Smoke tests against the running stack on the server.
#   1. backend health endpoint answers (with timeout)
#   2. frontend serves the app
#   3. published ports listen on loopback only
#   4. a request without a login is refused
#   5. every account sees exactly the indexes granted to it and gets 403 for any other index
# Usage: smoke-test.sh            (exit 0 = all checks passed)
set -euo pipefail
# shellcheck source=scripts/deploy-common.sh
source "$(dirname "$0")/deploy-common.sh"

HEALTH_TIMEOUT=${SMOKE_HEALTH_TIMEOUT:-60}
failures=0

fail() {
  say "  FAILED: $1"
  failures=$((failures + 1))
}

say "Smoke tests:"

# 1. Health check, retried until the timeout.
deadline=$((SECONDS + HEALTH_TIMEOUT))
until compose exec -T backend curl -fsS --max-time 5 http://localhost:5050/health >/dev/null 2>&1; do
  if ((SECONDS >= deadline)); then
    fail "backend /health did not answer within ${HEALTH_TIMEOUT}s"
    break
  fi
  sleep 3
done
((failures == 0)) && say "  ok: backend /health"

# 2. Frontend delivers the page, its scripts and the injected backend port.
if compose exec -T frontend sh -c \
  'curl -fsS http://localhost/ | grep -Fq search.js && curl -fsS http://localhost/settings.js | grep -Fq BACKEND_PORT' \
  >>"$LOG_FILE" 2>&1; then
  say "  ok: frontend serves the app"
else
  fail "frontend does not serve the app"
fi

# 3. No published port may listen on anything but loopback.
exposed=$(compose ps --format json | jq -s '[flatten[] | .Publishers // [] | .[]
  | select(.PublishedPort > 0 and .URL != "127.0.0.1" and .URL != "::1")] | length')
if [[ $exposed == 0 ]]; then
  say "  ok: ports published on loopback only"
else
  fail "$exposed published port(s) not on loopback"
fi

resolve_identity

if [[ -n $(backend_env PDFSEARCH_TRUSTED_PROXY_IP) ]]; then
  # With a fixed proxy address, loopback requests carry no identity; the access test needs the proxy.
  say "  skipped: access tests (fixed proxy address configured)"
elif [[ $ADMIN_LOGIN == - ]]; then
  # Single-user mode: the local user is the admin, nobody else can log in.
  response=$(api - /auth/me)
  if [[ $(status_of "$response") == 200 && $(body_of "$response" | jq -r .is_admin) == true ]]; then
    say "  ok: single-user mode, local access"
  else
    fail "single-user mode: local access does not work"
  fi
else
  # 4. Anonymous requests are refused.
  status=$(status_of "$(api - /indices)")
  if [[ $status == 401 || $status == 403 ]]; then
    say "  ok: request without login is refused"
  else
    fail "request without login returned HTTP $status instead of 401/403"
  fi

  # 5. Each account sees only its own indexes.
  config=$(access_config)
  admins=$(admin_logins | sort -u)
  all=$(body_of "$(api "$ADMIN_LOGIN" /auth/me)" | jq -c '.readable_indices // [] | sort')
  note "access test: $(jq -r '.users // {} | length' <<<"$config") accounts, $(jq length <<<"$all") indexes"
  if [[ -z $ADMIN_LOGIN || $all == '[]' ]]; then
    fail "access test: no admin account or no indexes found"
  fi

  account=0
  foreign_checks=0
  access_ok=1
  while IFS= read -r login; do
    account=$((account + 1))
    me=$(api "$login" /auth/me)
    if [[ $(status_of "$me") != 200 ]]; then
      note "account $account ($login): /auth/me HTTP $(status_of "$me")"
      fail "access test: account #$account is not recognized"
      access_ok=0
      continue
    fi
    if grep -Fxq "$login" <<<"$admins"; then
      if [[ $(body_of "$me" | jq -r .is_admin) != true ]]; then
        fail "access test: admin account #$account has no admin rights"
        access_ok=0
      fi
      continue
    fi
    # Expected: the granted indexes that exist. Actual: what the backend lets the account read.
    expected=$(jq -c --arg l "$login" --argjson all "$all" \
      '[(.users[$l].read // [])[] | select(. as $i | $all | index($i))] | unique' <<<"$config")
    actual=$(body_of "$me" | jq -c '(.readable_indices // []) | unique')
    if [[ $(body_of "$me" | jq -r .is_admin) != false || $expected != "$actual" ]]; then
      note "account $account ($login): expected $expected, got $actual"
      fail "access test: account #$account does not see exactly its own indexes"
      access_ok=0
      continue
    fi
    # Every other index must be refused on a data route.
    while IFS= read -r index; do
      status=$(status_of "$(api "$login" "/tasks?index_name=$index")")
      if [[ $status != 403 ]]; then
        note "account $account ($login): foreign index $index returned HTTP $status"
        fail "access test: account #$account reaches another account's index (HTTP $status)"
        access_ok=0
      fi
      foreign_checks=$((foreign_checks + 1))
    done < <(jq -r --argjson own "$actual" '.[] | select(. as $i | $own | index($i) | not)' <<<"$all")
  done < <(jq -r '.users // {} | keys[]' <<<"$config")
  # Guard against a loop that silently stopped early.
  note "access test: checked $account accounts, $foreign_checks foreign-index requests"
  if ((account != $(jq '.users // {} | length' <<<"$config"))); then
    fail "access test: not all accounts were checked"
    access_ok=0
  fi
  ((access_ok)) && say "  ok: every account sees only its own indexes"
fi

if ((failures > 0)); then
  say "Smoke tests failed ($failures problem(s))."
  exit 1
fi
say "Smoke tests passed."
