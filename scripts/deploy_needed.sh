#!/usr/bin/env bash
# Prints deploy=true|false: false only when production runs an ancestor of HEAD and no
# file production executes changed since. Unknown or unreachable revision: deploy.
set -Euo pipefail
base_url=${1:?Base URL required}
runtime=(
  app migrations config alembic.ini Dockerfile requirements.lock
  compose.production.yaml .env.example scripts/deploy.sh scripts/backup_sqlite.py
  scripts/prune_deployments.sh
  scripts/configure_lastfm.py scripts/seed.py scripts/stations.py scripts/check_lastfm.py
  scripts/check_collection_diagnostics.py scripts/check_media_discovery.py
  scripts/observe_collection.py
)
deployed=$(curl -fsS --max-time 20 "$base_url/api/version" 2>/dev/null |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["revision"])' 2>/dev/null || true)
if [[ $deployed =~ ^[0-9a-f]{40}$ ]] && git cat-file -e "$deployed^{commit}" 2>/dev/null &&
  git merge-base --is-ancestor "$deployed" HEAD &&
  git diff --quiet "$deployed" HEAD -- "${runtime[@]}"; then
  echo "Production runs $deployed; no runtime change since: nothing to deploy." >&2
  echo deploy=false
else
  echo "Production revision ${deployed:-unknown}: deploying." >&2
  echo deploy=true
fi
