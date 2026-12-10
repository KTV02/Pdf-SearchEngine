#!/usr/bin/env bash
# Install or update the deploy bundle on the server, by hand and after a review.
# Downloads the listed files at one Git revision, shows the difference to the installed
# bundle and replaces it only after confirmation. CI never runs this script.
#
# Usage: install-deploy-bundle.sh <git-ref> <deploy-dir>
set -euo pipefail

REPO="KTV02/Pdf-SearchEngine"
FILES=(
  app/docker-compose.yml
  app/compose.release.yml
  scripts/deploy-common.sh
  scripts/deploy.sh
  scripts/rollback.sh
  scripts/smoke-test.sh
  scripts/ssh-gate.sh
  scripts/install-deploy-bundle.sh
)

if [[ $# -ne 2 ]]; then
  echo "Usage: install-deploy-bundle.sh <git-ref> <deploy-dir>" >&2
  exit 64
fi
ref=$1
deploy_dir=$(cd "$2" && pwd)

revision=$(curl -fsS --max-time 20 "https://api.github.com/repos/$REPO/commits/$ref" | jq -r .sha)
[[ $revision =~ ^[0-9a-f]{40}$ ]] || { echo "Revision $ref not found." >&2; exit 1; }

new="$deploy_dir/bundle.new"
rm -rf "$new"
for file in "${FILES[@]}"; do
  mkdir -p "$new/$(dirname "$file")"
  curl -fsS --max-time 20 -o "$new/$file" "https://raw.githubusercontent.com/$REPO/$revision/$file"
done
chmod 755 "$new"/scripts/*.sh
printf '%s\n' "$revision" >"$new/.revision"

echo "Changes compared with the installed bundle (revision $revision):"
if [[ -d $deploy_dir/bundle ]]; then
  diff -ru "$deploy_dir/bundle" "$new" || true
else
  echo "(no bundle installed yet)"
fi

read -r -p "Install this bundle? [y/N] " answer
if [[ $answer != [yY] ]]; then
  rm -rf "$new"
  echo "Not installed."
  exit 1
fi
rm -rf "$deploy_dir/bundle.prev"
if [[ -d $deploy_dir/bundle ]]; then
  mv "$deploy_dir/bundle" "$deploy_dir/bundle.prev"
fi
mv "$new" "$deploy_dir/bundle"
echo "Installed revision $revision."
if [[ -d $deploy_dir/bundle.prev ]]; then
  echo "The previous bundle is in bundle.prev."
fi
