#!/usr/bin/env bash
# Post the deploy result to Discord. Runs in CI after deploy.sh; works locally too.
#
# Usage: DISCORD_WEBHOOK_URL=... notify-discord.sh <deploy-exit-code> <tag>
set -euo pipefail

code=${1:-}
tag=${2:-?}

case $code in
  0) text="✅ PdfSearch $tag is live. Health check and smoke tests passed." ;;
  3) text="↩️ PdfSearch $tag failed its checks. Rolled back automatically; the previous version is running and passed the checks." ;;
  4) text="🚨 **ROLLBACK FAILED** 🚨 PdfSearch $tag failed its checks and the previous version could not be restored. Manual action needed now." ;;
  5) text="⏸️ PdfSearch $tag not deployed: the release changes the deploy bundle. Review and install it on the server, then deploy by hand." ;;
  6) text="⏸️ PdfSearch $tag not deployed: documents were still being processed. Nothing changed; deploy by hand later." ;;
  2) text="⚠️ PdfSearch $tag not deployed: a pre-deploy check failed. Nothing changed." ;;
  *) text="⚠️ PdfSearch $tag: deploy step did not complete (server unreachable or an earlier step failed, code ${code:-none})." ;;
esac

if [[ -n ${GITHUB_RUN_ID:-} ]]; then
  text+=$'\n'"${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
fi

if [[ -z ${DISCORD_WEBHOOK_URL:-} ]]; then
  echo "No Discord webhook set; message: $text"
  exit 0
fi

# Only the failed rollback pings everyone in the channel.
if [[ $code == 4 ]]; then
  payload=$(jq -n --arg c "@here $text" '{content: $c, allowed_mentions: {parse: ["everyone"]}}')
else
  payload=$(jq -n --arg c "$text" '{content: $c, allowed_mentions: {parse: []}}')
fi
curl -fsS --max-time 20 -H 'Content-Type: application/json' --data "$payload" "$DISCORD_WEBHOOK_URL" >/dev/null
echo "Discord notified."
