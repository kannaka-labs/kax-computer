#!/bin/bash
# Build the film disk (Bloodshot) from runner/film/Dockerfile, as squashfs.
# Needs about 6 GB free while it runs, and stops before the host runs short.
#
#   build_film_disk.sh [out.sqfs]
set -euo pipefail
OUT="${1:-/srv/kax/runner/bloodshot.sqfs}"
HERE="$(cd "$(dirname "$0")" && pwd)"
TAG="kax-runner-film:build"
TMP="${TMPDIR:-$HOME}/.kax-runner-film.tmp"
free() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
[ "$(free)" -ge "${NEED_GB:-9}" ] || { echo "only $(free)G free"; exit 1; }
( while sleep 5; do [ "$(free)" -ge "${KEEP_GB:-4}" ] || { echo "stopped: $(free)G free"; kill $$; exit; }; done ) & GUARD=$!
trap 'kill $GUARD 2>/dev/null || true; docker rm -f kax-film-export >/dev/null 2>&1 || true; docker rmi -f "$TAG" >/dev/null 2>&1 || true; rm -f "$TMP"' EXIT

docker build -q -t "$TAG" -f "$HERE/film/Dockerfile" "$HERE" >/dev/null
docker create --name kax-film-export "$TAG" >/dev/null
rm -f "$TMP"
docker export kax-film-export | nice sqfstar -comp zstd -processors 6 -quiet "$TMP"
sudo install -m 644 -o root -g root "$TMP" "$OUT.new" && sudo mv -f "$OUT.new" "$OUT"
echo "film disk: $OUT ($(du -h "$OUT" | cut -f1)) init=$(sha256sum "$HERE/run_init.py" | cut -c1-12)"
