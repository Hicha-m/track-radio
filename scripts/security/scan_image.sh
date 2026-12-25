#!/usr/bin/env bash
# Scans a local Docker image with Trivy and reports to the GitHub job summary.
# Exit 1 when a CRITICAL vulnerability already has a fix; HIGH ones are only listed,
# and those without a fix are only counted: nothing could be done about them here.
set -Eeuo pipefail
image=${1:?Image name required}
# trivy 0.77.0, pinned by digest: a tag can be moved to a malicious image, as
# happened to Trivy in March 2026 (GHSA-69fq-xp46-6x23). CI checks its signature.
trivy=${TRIVY_IMAGE:?Trivy image pinned by digest required}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -m 777 "$work/out"
# The scanner reads an archive: it never gets the Docker socket.
docker save "$image" -o "$work/image.tar"
chmod 644 "$work/image.tar"
docker run --rm -v "$work/image.tar:/image.tar:ro" -v "$work/out:/out" "$trivy" \
  image --quiet --scanners vuln --timeout 10m --format json --output /out/report.json \
  --input /image.tar
python3 "$(dirname "$0")/trivy_verdict.py" "$work/out/report.json"
