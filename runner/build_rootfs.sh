#!/bin/bash
# Build the runner's shared, read-only root disk from runner/Dockerfile.
# Unprivileged: docker build, then the image goes straight into an ext4 file
# as a tarball (no unpacked copy on disk; the host is short of room).
#
#   build_rootfs.sh [out.ext4]        (SIZE=6G to override)
set -euo pipefail
OUT="${1:-/srv/kax/runner/rootfs.ext4}"
SIZE="${SIZE:-6G}"
HERE="$(cd "$(dirname "$0")" && pwd)"
TAG="kax-runner-tools:build"

docker build -q -t "$TAG" "$HERE" >/dev/null
cid=$(docker create "$TAG")
trap 'docker rm -f "$cid" >/dev/null 2>&1 || true; rm -f "${TMPDIR:-$HOME}/.kax-runner-rootfs.tmp"' EXIT
TMP="${TMPDIR:-$HOME}/.kax-runner-rootfs.tmp"
rm -f "$TMP"
truncate -s "$SIZE" "$TMP"
# -d takes a tarball; "-" is standard input
docker export "$cid" | /usr/sbin/mkfs.ext4 -q -F -L kaxrun -d - "$TMP"
/usr/sbin/e2fsck -fn "$TMP" >/dev/null
# the live disk belongs to root and is read by every runner machine
sudo install -d -m 755 -o root -g root "$(dirname "$OUT")"
sudo install -m 644 -o root -g root "$TMP" "$OUT.new" && sudo mv -f "$OUT.new" "$OUT"
rm -f "$TMP"
docker rm -f "$cid" >/dev/null
# the image is only a step on the way to the disk
docker rmi -f "$TAG" >/dev/null 2>&1 || true
docker builder prune -f >/dev/null 2>&1 || true
echo "rootfs: $OUT ($(du -h "$OUT" | cut -f1) used of $SIZE) init=$(sha256sum "$HERE/run_init.py" | cut -c1-12)"
