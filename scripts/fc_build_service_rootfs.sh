#!/bin/bash
# Build a named, read-only rootfs for KAX service machines from the Dockerfile
# at machine/services/<name>/ (docs/SERVICE-MACHINES.md). The image brings the
# software a service needs (Node, say); this script adds the three guest files
# every service machine needs: /sbin/init, the vsock agent, and the static
# file server. The application is NOT baked in: it lives on the machine's data
# disk (scripts/service_install.sh), so one image serves many machines and an
# application update never rebuilds a rootfs.
# Runs unprivileged, like fc_build_rootfs.sh: docker export + mkfs.ext4 -d.
# A running machine keeps the image it booted; the new one is used from the
# next start.
#
#   fc_build_service_rootfs.sh <name> [out.ext4]      (SIZE=1024M to override)
set -euo pipefail
NAME="${1:?usage: fc_build_service_rootfs.sh <name> [out.ext4]}"
if ! [[ "$NAME" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]; then
  echo "invalid image name: $NAME" >&2
  exit 2
fi
OUT="${2:-${KAX_BASE:-/srv/kax}/fc/services/$NAME.ext4}"
SIZE="${SIZE:-1024M}"
HERE="$(cd "$(dirname "$0")" && pwd)"
# guest files live in machine/ in the repo; on a host they sit next to this script
GUEST="$HERE/../machine"; [ -f "$GUEST/fc_init.py" ] || GUEST="$HERE"
CONTEXT="$GUEST/services/$NAME"
if [ ! -f "$CONTEXT/Dockerfile" ]; then
  echo "no Dockerfile at $CONTEXT" >&2
  exit 2
fi
IMAGE="kax-service-$NAME"

docker build -t "$IMAGE" "$CONTEXT"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/root"
cid="$(docker create "$IMAGE")"
docker export "$cid" | tar -x -p --no-same-owner --exclude='dev/*' -C "$work/root"
docker rm -f "$cid" >/dev/null
# files are extracted as the build user, so a setuid binary would setuid to
# THAT user inside the guest; no service needs one
chmod -R u-s,g-s "$work/root" 2>/dev/null || true

# init and the agent name this interpreter path; an image must provide it
if [ ! -x "$work/root/usr/local/bin/python3" ]; then
  echo "image $IMAGE has no /usr/local/bin/python3 (init and the agent run on it)" >&2
  exit 1
fi
install -m 755 "$GUEST/fc_init.py"                  "$work/root/sbin/init"
install -m 755 "$GUEST/fc_agent.py"                 "$work/root/usr/local/bin/fc_agent.py"
install -m 755 "$GUEST/services/static_server.py"   "$work/root/usr/local/bin/static_server.py"
mkdir -p "$work/root"/{home/kax,proc,sys,dev,tmp,run,mnt}
# the root is mounted ro; anything a program wants to write goes to tmpfs or the data disk
rm -rf "$work/root/root/.cache" 2>/dev/null || true

mkdir -p "$(dirname "$OUT")"
tmpout="$OUT.tmp"
rm -f "$tmpout"
truncate -s "$SIZE" "$tmpout"
/usr/sbin/mkfs.ext4 -q -F -L kaxsvc -d "$work/root" "$tmpout"
mv -f "$tmpout" "$OUT"
echo "service rootfs: $OUT ($(du -h "$OUT" | cut -f1) used of $SIZE) from $IMAGE"
echo "  init=$(sha256sum "$GUEST/fc_init.py" | cut -c1-12) agent=$(sha256sum "$GUEST/fc_agent.py" | cut -c1-12) static=$(sha256sum "$GUEST/services/static_server.py" | cut -c1-12)"
