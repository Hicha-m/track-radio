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
  # Every deployment leaves a full copy of the database: without rotation they filled
  # the disk (95 % on 2026-12-22). The most recent ones are kept, whatever happens next.
  keep=${BACKUPS_KEPT:-3}
  [[ $keep =~ ^[1-9][0-9]*$ ]] || { echo 'BACKUPS_KEPT must be at least 1' >&2; exit 1; }
  mapfile -t snapshots < <(find backups -mindepth 2 -maxdepth 2 -name database.sqlite \
    -path 'backups/20*T*Z/*' -size +0 | sort)
  for ((i = 0; i < ${#snapshots[@]} - keep; i++)); do
    echo "[deploy] Removing the old database copy ${snapshots[i]}."
    rm -f -- "${snapshots[i]}"
  done
  # The snapshot, then its archive, exist together for a moment.
  database_mib=$(compose exec -T api stat -c %s /app/data/radio.db | awk '{print int($1 / 1048576)}')
  free_mib=$(df -Pm . | awk 'NR == 2 {print $4}')
  if ((free_mib < database_mib * 2 + 512)); then
    echo "Only $free_mib MiB free for two copies of $database_mib MiB: nothing deployed." >&2
    exit 1
  fi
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
  # Capacity facts only (no data, no configuration): they explain slow deployments.
  echo "[deploy] Host: $(nproc) CPU, load $(cut -d' ' -f1-3 /proc/loadavg)," \
    "$(awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{printf "%d/%d", a/1024, t/1024}' /proc/meminfo) MiB memory available."
  compose exec -T api sh -c 'for f in /app/data/radio.db /app/data/radio.db-wal; do
    [ -f "$f" ] && echo "[deploy] ${f##*/}: $(( $(stat -c %s "$f") / 1048576 )) MiB"; done' || true
  echo '[deploy] Stopping collection before the snapshot.'
  compose stop "${workers[@]}"
  # Deployments are serialized by the lock: any older snapshot is a leftover of an
  # interrupted run and only wastes space in the data volume.
  compose exec -T api sh -c 'rm -f /app/data/deploy-*.sqlite'
  snapshot="/app/data/deploy-$stamp.sqlite"
  echo '[deploy] Creating a consistent SQLite snapshot before migrations.'
  # The full check has its own budget so that copy and check always fit in the timeout.
  if ! timeout --kill-after=30 900 \
    docker compose -f compose.yaml exec -T api python - /app/data/radio.db "$snapshot" \
    --check-seconds 420 < "$release/scripts/backup_sqlite.py"; then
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
  # A long migration keeps the API unhealthy past the wait, and Compose then leaves
  # the workers stopped: wait for the API, then start them.
  echo '[deploy] API not healthy yet (migration still running?): waiting up to 30 min.'
  for _ in $(seq 1 180); do
    status=$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -q api)" 2>/dev/null || true)
    [[ $status == healthy ]] && break
    sleep 10
  done
  if ! compose up -d --wait --wait-timeout 420; then
    compose logs --tail 80 >&2
    echo 'Deployment failed. Backups retained; no automatic database downgrade.' >&2
    exit 1
  fi
fi
# As soon as the containers are healthy: the checks below can fail for reasons unrelated
# to this version, and every such run would leave one more full snapshot behind.
# Bounded and never fatal: what is left is removed by the next deployment.
timeout --kill-after=10 300 bash "$release/scripts/prune_deployments.sh" "$image" ||
  echo '[deploy] Retention incomplete: the next deployment resumes it.' >&2
if [[ -s "$release/lastfm.key" ]]; then
  # Optional provider: a failure is a GitHub warning with its status, not a failed deploy.
  compose exec -T api python scripts/check_lastfm.py
fi
if [[ -s "$release/youtube.key" ]]; then
  compose exec -T api python - <<'PY'
import asyncio
import sys
import time
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from app.database import SessionLocal
from app.services.youtube import discover

def search():
    # Workers catch up right after a restart: SQLite's write lock can stay busy longer
    # than one 5 s wait on this small server. Only that error is retried, 2 min at most.
    for attempt in range(6):
        try:
            with SessionLocal() as db:
                return asyncio.run(discover("Michael Jackson", "Billie Jean", db))
        except OperationalError:
            if attempt == 5:
                raise
            time.sleep(20)

try:
    result = search()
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
