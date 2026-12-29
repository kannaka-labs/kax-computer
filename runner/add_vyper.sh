#!/bin/bash
# Add Vyper to the runner's root disk without rebuilding the rest of it.
#
# Works on a copy: everything already on the disk stays byte for byte as it
# was, so the other toolkits cannot change version by accident. Machines that
# are running keep the old disk (each holds its own link to it).
#
#   add_vyper.sh make [in.ext4] [out.ext4]    builds the new disk beside the live one
#   add_vyper.sh swap [new.ext4] [live.ext4]  puts it live, keeping the old one as .before-vyper
set -euo pipefail
LIVE=/srv/kax/runner/rootfs.ext4
HERE="$(cd "$(dirname "$0")" && pwd)"
TAG="kax-runner-vyper:build"
free() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }

make_disk() {
  local in="${1:-$LIVE}" out="${2:-$LIVE.vyper}" mnt cid
  [ "$(free)" -ge "${NEED_GB:-5}" ] || { echo "only $(free)G free"; exit 1; }
  docker build -q -t "$TAG" "$HERE/vyper" >/dev/null
  cid=$(docker create "$TAG")
  mnt=$(mktemp -d)
  trap "sudo umount '$mnt' 2>/dev/null || true; rmdir '$mnt' 2>/dev/null || true; docker rm -f $cid >/dev/null 2>&1 || true; docker rmi -f $TAG >/dev/null 2>&1 || true" EXIT
  sudo cp --sparse=always "$in" "$out"
  sudo mount -o loop,nosuid,nodev "$out" "$mnt"
  sudo rm -rf "$mnt/opt/vyper"
  docker cp "$cid:/opt/vyper" - | sudo tar -xf - -C "$mnt/opt" --no-same-owner
  sudo ln -sfn /opt/vyper/bin/vyper "$mnt/usr/local/bin/vyper"
  sudo umount "$mnt"
  sudo /usr/sbin/e2fsck -fn "$out" >/dev/null
  echo "new disk: $out ($(sudo du -h "$out" | cut -f1) used)"
}

swap() {
  local new="${1:-$LIVE.vyper}" live="${2:-$LIVE}"
  [ -s "$new" ] || { echo "no $new"; exit 1; }
  sudo ln -f "$live" "$live.before-vyper"
  sudo mv -f "$new" "$live"
  echo "live: $live (back: sudo mv $live.before-vyper $live)"
}

case "${1:-}" in
  make) shift; make_disk "$@" ;;
  swap) shift; swap "$@" ;;
  *) sed -n '2,11p' "$0"; exit 2 ;;
esac
