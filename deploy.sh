#!/usr/bin/env bash
# Update the bot from GitHub and rebuild/restart it when there are new commits.
#
#   ./deploy.sh           deploy only if origin/main has new commits (cron-friendly: silent otherwise)
#   ./deploy.sh --force   rebuild and restart regardless
#
# Cron (every 5 minutes):
#   */5 * * * * /home/discordbot/RustBot/deploy.sh >> /home/discordbot/RustBot/deploy.log 2>&1
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

BRANCH="${DEPLOY_BRANCH:-main}"

if docker compose version >/dev/null 2>&1; then
    compose=(docker compose)
else
    compose=(docker-compose)
fi

mkdir -p state
# Credentials live here: keep them private to this user
chmod 700 state
[[ -f .env ]] && chmod 600 .env

git fetch --quiet origin "$BRANCH"
local_rev="$(git rev-parse HEAD)"
remote_rev="$(git rev-parse "origin/$BRANCH")"

if [[ "${1:-}" != "--force" && "$local_rev" == "$remote_rev" ]]; then
    exit 0
fi

echo "$(date -Is) deploying ${remote_rev:0:7}: $(git log -1 --format=%s "$remote_rev")"
git merge --ff-only --quiet "origin/$BRANCH"
"${compose[@]}" up -d --build --remove-orphans
docker image prune -f >/dev/null
echo "$(date -Is) done"
