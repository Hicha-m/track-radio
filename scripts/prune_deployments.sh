#!/usr/bin/env bash
# Retention once the new containers are healthy: keeps the newest full database snapshots and
# the images of the current and previous versions. Run from the production directory.
set -Eeuo pipefail
keep=2
current=${1:?Deployed image digest required}
repository=${current%@*}

# Only timestamped archives holding a full snapshot count: the older compressed
# archives and anything placed there by hand are never touched.
snapshots=()
archives=()
for path in backups/*/; do
  name=$(basename "$path")
  [[ $name =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || continue
  archives+=("$name")
  [[ -f backups/$name/database.sqlite ]] && snapshots+=("$name")
done

# Each archive records the image it replaced: the newest different one is the previous.
previous=
for ((i = ${#archives[@]} - 1; i >= 0; i--)); do
  image=$(sed -n 's/^RADIO_IMAGE=//p' "backups/${archives[i]}/image.env" 2>/dev/null || true)
  if [[ -n $image && $image != "$current" ]]; then
    previous=$image
    break
  fi
done

for ((i = 0; i < ${#snapshots[@]} - keep; i++)); do
  rm -rf -- "backups/${snapshots[i]}"
  echo "[retention] Removed backup ${snapshots[i]}."
done

if [[ -z $previous ]]; then
  echo '[retention] Previous image unknown: images left as they are.'
  exit 0
fi
# Without --force, Docker itself refuses to remove an image a container uses.
docker image ls --digests --format '{{.Repository}}@{{.Digest}}' "$repository" | sort -u |
  while read -r image; do
    [[ $image == "$repository@sha256:"* ]] || continue
    [[ $image == "$current" || $image == "$previous" ]] && continue
    if docker image rm "$image" < /dev/null > /dev/null; then
      echo "[retention] Removed image $image."
    fi
  done
