#!/bin/bash
# Build the shared, read-only Firecracker rootfs for KAX machines from the
# kax-machine docker image (same bits the container tenants run), plus the
# three guest files a microVM needs: /sbin/init, the vsock agent, and the
# runtime. Runs unprivileged: docker export + mkfs.ext4 -d need no root.
#
#   fc_build_rootfs.sh [image] [out.ext4]      (SIZE=1024M to override)
set -euo pipefail
IMAGE="${1:-${KAX_MACHINE_IMAGE:-kax-machine:0.6}}"
OUT="${2:-/srv/kax/fc/rootfs.ext4}"
SIZE="${SIZE:-1024M}"
HERE="$(cd "$(dirname "$0")" && pwd)"
# guest files live in machine/ in the repo; on a host they sit next to this script
GUEST="$HERE/../machine"; [ -f "$GUEST/fc_init.py" ] || GUEST="$HERE"
RUNTIME="${KAX_RUNTIME_PY:-/srv/kax/runtime/runtime.py}"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/root"
cid=$(docker create "$IMAGE")
docker export "$cid" | tar -x -p --no-same-owner --exclude='dev/*' -C "$work/root"
docker rm -f "$cid" >/dev/null
# files are extracted as the build user, so a setuid binary (mount, su, ...)
# would setuid to THAT user inside the guest and drop root's privileges
chmod -R u-s,g-s "$work/root" 2>/dev/null || true

install -m 755 "$GUEST/fc_init.py"  "$work/root/sbin/init"
install -m 755 "$GUEST/fc_agent.py" "$work/root/usr/local/bin/fc_agent.py"
install -m 644 "$RUNTIME"          "$work/root/runtime.py"
mkdir -p "$work/root"/{home/kax,proc,sys,dev,tmp,run,mnt}
# the root is mounted ro; anything python wants to write goes to tmpfs
rm -rf "$work/root/root/.cache" 2>/dev/null || true

mkdir -p "$(dirname "$OUT")"
tmpout="$OUT.tmp"
rm -f "$tmpout"
truncate -s "$SIZE" "$tmpout"
/usr/sbin/mkfs.ext4 -q -F -L kaxroot -d "$work/root" "$tmpout"
mv -f "$tmpout" "$OUT"
echo "rootfs: $OUT ($(du -h "$OUT" | cut -f1) used of $SIZE) from $IMAGE"
echo "  init=$(sha256sum "$GUEST/fc_init.py" | cut -c1-12) agent=$(sha256sum "$GUEST/fc_agent.py" | cut -c1-12) runtime=$(sha256sum "$RUNTIME" | cut -c1-12)"
