#!/bin/bash
# Put an application, its environment, or one file onto a KAX service
# machine's data disk (docs/SERVICE-MACHINES.md). Runs as root: it loop-mounts
# the machine's ext4 image. The machine must be stopped first
# (scripts/service_ctl.py stop <id>): an ext4 mounted twice is a corrupt ext4.
#
#   sudo service_install.sh <machine-id> <app.tar|app.tar.gz>
#       Unpack the tarball as <disk>/app (root-owned, read-only to the
#       service). The app it replaces is kept once, as <disk>/app.prev.
#   sudo service_install.sh <machine-id> --env <file>
#       Replace the service's variables (KEY=VALUE lines). The KAX_* lines
#       written at create time (the command, the id, an LLM key) are kept.
#   sudo service_install.sh <machine-id> --put <file> <path-on-disk>
#       Copy one file (an API key file, say), readable by the service only.
#
# Refuses: a machine that is running, not marked stopped in the roster, or
# already mounted; a tarball with absolute paths, `..`, hard links, devices
# or more bytes than the disk has free.
set -euo pipefail

BASE="${KAX_BASE:-/srv/kax}"
SERVICE_GID=10001   # the service user in the guest (machine/fc_init.py)

usage() {
  sed -n '7,14p' "$0" >&2
  exit 2
}
die() {
  echo "service_install: $*" >&2
  exit 1
}

[ "$#" -ge 2 ] || usage
MID="$1"
shift
[[ "$MID" =~ ^[a-z][a-z0-9-]{1,22}[a-z0-9]$ ]] || die "invalid machine id: $MID"
DEST=""
case "$1" in
  --env) [ "$#" -eq 2 ] || usage; MODE=env; SRC="$2" ;;
  --put) [ "$#" -eq 3 ] || usage; MODE=put; SRC="$2"; DEST="$3" ;;
  -*)    usage ;;
  *)     [ "$#" -eq 1 ] || usage; MODE=app; SRC="$1" ;;
esac
[ -f "$SRC" ] || die "no such file: $SRC"
[ "$(id -u)" -eq 0 ] || die "must run as root (it loop-mounts the data disk)"

FC="$BASE/machines/$MID/fc"
DISK="$FC/home.ext4"
ROSTER="$BASE/manager/roster.json"
[ -f "$DISK" ] || die "no data disk at $DISK"

# --- the machine must be down, and must stay down while the disk is mounted
python3 - "$ROSTER" "$MID" <<'PY' || die "$MID is not a service machine marked stopped in the roster (run: service_ctl.py stop $MID)"
import json, sys
entry = json.load(open(sys.argv[1])).get(sys.argv[2])
svc = entry.get("service") if isinstance(entry, dict) else None
sys.exit(0 if isinstance(svc, dict) and svc.get("stopped") is True else 1)
PY
if [ -f "$FC/firecracker.pid" ]; then
  pid="$(tr -cd '0-9' < "$FC/firecracker.pid")"
  if [ -n "$pid" ] && grep -qa firecracker "/proc/$pid/cmdline" 2>/dev/null; then
    die "$MID is still running (pid $pid); wait for the stop to finish"
  fi
fi
[ -z "$(losetup -j "$DISK")" ] || die "$DISK is already attached to a loop device"
[ ! -e "$FC/install.lock" ] || die "$FC/install.lock exists: another install is running, or one died (remove it once you are sure)"

MNT=""
cleanup() {
  if [ -n "$MNT" ]; then
    if mountpoint -q "$MNT"; then
      sync
      umount "$MNT" || echo "service_install: could not unmount $MNT; the lock stays, do not start $MID" >&2
    fi
    if ! mountpoint -q "$MNT"; then
      rmdir "$MNT" 2>/dev/null || true
      rm -f "$FC/install.lock"
    fi
  else
    rm -f "$FC/install.lock"
  fi
}
# The manager will not start the machine while this file exists.
( set -o noclobber; echo "$$" > "$FC/install.lock" ) || die "could not take $FC/install.lock"
trap cleanup EXIT
MNT="$(mktemp -d /tmp/kax-install.XXXXXX)"
# noexec/nosuid/nodev: nothing on a tenant's disk runs or gains privilege here.
mount -o loop,rw,nosuid,nodev,noexec "$DISK" "$MNT"

# The disk's content is the tenant's: a symlink on it may point anywhere on
# this host. Nothing below writes through one. Checks read from variables,
# not pipelines: under pipefail a `tar | grep -q` that matches early reports
# tar's SIGPIPE as a failure, and the check would pass what it should refuse.

case "$MODE" in
  app)
    names="$(tar -tf "$SRC")" || die "cannot read tarball $SRC"
    listing="$(tar -tvf "$SRC" --numeric-owner)" || die "cannot read tarball $SRC"
    [ -n "$names" ] || die "tarball is empty"
    if grep -qE '(^/|(^|/)[.][.](/|$))' <<<"$names"; then
      die "tarball has an absolute path or a .. component"
    fi
    if grep -qvE '^[-dl]' <<<"$listing"; then
      die "tarball has a hard link, device, fifo or socket; only files, directories and symlinks are accepted"
    fi
    need="$(awk '{ n += $3 } END { printf "%d", n * 1.1 + 4096 * NR }' <<<"$listing")"
    rm -rf -- "$MNT/app.new" "$MNT/app.prev"
    avail="$(df --output=avail -B1 "$MNT" | tail -n 1 | tr -d ' ')"
    [ "$need" -le "$avail" ] || die "application needs about $need bytes, the disk has $avail free"
    mkdir "$MNT/app.new"
    tar -xf "$SRC" -C "$MNT/app.new" --no-same-owner --no-same-permissions
    chown -hR 0:0 "$MNT/app.new"
    chmod -R u-s,g-s,go-w,a+rX "$MNT/app.new"
    if [ -e "$MNT/app" ] || [ -L "$MNT/app" ]; then
      mv -T -- "$MNT/app" "$MNT/app.prev"
    fi
    mv -T -- "$MNT/app.new" "$MNT/app"
    echo "installed $SRC as app/ on $MID ($(du -sh "$MNT/app" | cut -f1)); the app before it, if any, is app.prev/"
    ;;
  env)
    body="$(grep -vE '^[[:space:]]*(#.*)?$' "$SRC" || true)"
    if [ -n "$body" ] && grep -qvE '^[A-Za-z_][A-Za-z0-9_]*=.*$' <<<"$body"; then
      die "$SRC: every line must be KEY=VALUE, a comment or blank"
    fi
    if grep -qE '^KAX_' <<<"$body"; then
      die "$SRC: KAX_* names are set at create time and cannot be set here"
    fi
    if [ ! -d "$MNT/.kax" ] || [ -L "$MNT/.kax" ]; then
      die "the disk has no .kax directory"
    fi
    old="$MNT/.kax/env"
    new="$MNT/.kax/env.new"
    rm -f -- "$new"
    ( umask 077
      if [ -f "$old" ] && [ ! -L "$old" ]; then grep -E '^KAX_' "$old" || true; fi
      if [ -n "$body" ]; then printf '%s\n' "$body"; fi
    ) > "$new"
    chown 0:0 "$new"
    chmod 600 "$new"
    mv -T -- "$new" "$old"
    echo "replaced the service environment on $MID; names now set: $(grep -vE '^KAX_' "$old" | cut -d= -f1 | tr '\n' ' ')"
    ;;
  put)
    [[ "$DEST" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$ ]] \
      || die "destination must be a relative path of plain names (no .., no leading dot): $DEST"
    case "$DEST" in
      app|app/*|app.new|app.new/*|app.prev|app.prev/*|log|log/*)
        die "destination is inside a directory this tool or the guest init owns: $DEST" ;;
    esac
    dir="$MNT"
    IFS=/ read -r -a parts <<<"$(dirname "$DEST")"
    for part in "${parts[@]}"; do
      [ "$part" != "." ] || continue
      dir="$dir/$part"
      if [ -L "$dir" ]; then
        die "$part on the disk is a symlink; refusing to write through it"
      elif [ ! -e "$dir" ]; then
        mkdir -- "$dir"
      elif [ ! -d "$dir" ]; then
        die "$part on the disk is not a directory"
      fi
    done
    if [ -L "$MNT/$DEST" ] || [ -d "$MNT/$DEST" ]; then
      die "destination exists and is a symlink or a directory"
    fi
    install -m 0640 -o 0 -g "$SERVICE_GID" -T -- "$SRC" "$MNT/$DEST"
    echo "copied to $DEST on $MID (mode 0640, group = the service user)"
    ;;
esac
sync
echo "done; start it with: service_ctl.py start $MID"
