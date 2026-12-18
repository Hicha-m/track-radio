#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

# Executed on the VPS, from a unique upload directory.
image=${1:?Image digest required}
release=$PWD
mkdir -p "$HOME/track-radio/backups"
cd "$HOME/track-radio"
exec 9>.deploy.lock
flock -n 9 || { echo 'Another deployment is running'; exit 1; }
export RADIO_IMAGE="$image"
compose() { docker compose -f compose.yaml "$@"; }

echo '[deploy] Pulling validated image.'
docker pull "$image"
# Preserve the previous configuration and take a snapshot using the running image,
# before new migrations or station synchronization can change the database.
if [[ -f compose.yaml ]]; then
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  archive="backups/$stamp"
  mkdir "$archive"
  cp compose.yaml .env image.env "$archive/"
  cp -r config "$archive/"
  if [[ -z $(compose ps --status running -q api) ]]; then
    echo 'Existing API is stopped: refusing to deploy without a backup.' >&2
    exit 1
  fi
  # Writers are stopped first: the snapshot then reflects the last collected state and
  # cannot be slowed down by collection commits. They restart if the backup fails.
  workers=(collector)
  if compose config --services | grep -Fxq discovery; then
    workers+=(discovery)
  fi
  echo '[deploy] Stopping collection before the snapshot.'
  compose stop "${workers[@]}"
  # Deployments are serialized by the lock: any older snapshot is a leftover of an
  # interrupted run and only wastes space in the data volume.
  compose exec -T api sh -c 'rm -f /app/data/deploy-*.sqlite'
  snapshot="/app/data/deploy-$stamp.sqlite"
  echo '[deploy] Creating a consistent SQLite snapshot before migrations.'
  if ! timeout --kill-after=30 900 \
    docker compose -f compose.yaml exec -T api python - /app/data/radio.db "$snapshot" \
    < "$release/scripts/backup_sqlite.py"; then
    echo 'SQLite snapshot failed or timed out: restarting collection, nothing deployed.' >&2
    compose exec -T api rm -f "$snapshot" || true
    compose start "${workers[@]}" || true
    exit 1
  fi
  echo '[deploy] Copying the verified database snapshot to the private archive.'
  compose cp "api:$snapshot" "$archive/database.sqlite"
  compose exec -T api rm -f "$snapshot"
fi

echo '[deploy] Installing the new runtime configuration.'
cp "$release/compose.production.yaml" compose.yaml
mkdir -p config
cp "$release/config/stations.json" config/stations.json
# The container runs as uid 10001; only public station configuration is readable.
chmod 755 config
chmod 644 config/stations.json
if [[ ! -f .env ]]; then
  cp "$release/.env.example" .env
fi
printf 'RADIO_IMAGE=%s\n' "$image" > image.env
# Compose reads the pinned image on future manual restarts, too.
sed -i '/^RADIO_IMAGE=/d' .env
printf '\nRADIO_IMAGE=%s\n' "$image" >> .env
chmod 600 .env image.env
if [[ -s "$release/lastfm.key" ]]; then
  python3 "$release/scripts/configure_lastfm.py" "$release/lastfm.key" .env
fi
if [[ -s "$release/youtube.key" ]]; then
  python3 "$release/scripts/configure_lastfm.py" "$release/youtube.key" .env YOUTUBE_API_KEY
fi
echo '[deploy] Starting services and waiting for health checks.'
if ! compose up -d --wait --wait-timeout 420; then
  compose logs --tail 80 >&2
  echo 'Deployment failed. Backups retained; no automatic database downgrade.' >&2
  exit 1
fi
if [[ -s "$release/lastfm.key" ]]; then
  compose exec -T api python - <<'PY'
import asyncio
import sys
import httpx
from app.services.providers import search_lastfm

async def verify():
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "RadioTracker/0.1"}) as client:
        for artist, title, page in [(None, "Believe", 1), (None, "Believe", 2), ("GRADUR", "Comme un sheguey", 1)]:
            result = await search_lastfm(client, artist, title, page, 10)
            if not result["candidates"]:
                raise ValueError("No Last.fm results")
            print("Last.fm production search verified, page", page)
try:
    asyncio.run(verify())
except Exception as error:
    print("Last.fm verification failed:", type(error).__name__)
    sys.exit(1)
PY
fi
if [[ -s "$release/youtube.key" ]]; then
  compose exec -T api python - <<'PY'
import asyncio
import sys
from fastapi import HTTPException
from app.database import SessionLocal
from app.services.youtube import discover

try:
    with SessionLocal() as db:
        result = asyncio.run(discover("Michael Jackson", "Billie Jean", db))
    if not result["candidates"]:
        raise ValueError("No matching embeddable video")
    print("YouTube production search verified:", result["status"])
except HTTPException as error:
    if error.status_code != 429:
        print("YouTube verification failed: HTTP", error.status_code)
        sys.exit(1)
    print("YouTube persistent quota/backoff respected; no extra search performed")
except Exception as error:
    print("YouTube verification failed:", type(error).__name__)
    sys.exit(1)
PY
fi
compose exec -T api python scripts/check_collection_diagnostics.py
compose exec -T api python scripts/observe_collection.py --seconds 360
compose exec -T discovery python scripts/check_media_discovery.py
echo 'Deployment healthy'
