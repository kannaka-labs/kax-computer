#!/bin/bash
# Builds the Rattle disk (/srv/kax/runner/rattle.sqfs) for the build runner.
#
# The disk holds two folders:
#   opt/    what the guest sees at /opt/rattle: Rattle's source with its
#           compiler, Bazel, a bazel wrapper and the default lockfile
#   bazel/  a Bazel output root in which Rattle's core and std libraries
#           are already proved, for a workspace at /work/project. The guest lays a
#           writable layer over it at /work/.bazel, so a job reuses every
#           proof and copies nothing.
#
# The proving happens in a chroot of the runner's own root disk, at the paths
# and with the environment a job has, so the cached actions match.
# Run as root, with BAZEL_BIN (bazel 9.3.1) and RATTLE_SRC set.
# Phases: [mount] | stage | build | pack | [umount] | clean. The build needs
# about 15 GiB of memory and takes about 11 minutes on 12 cores; its files
# take about 10 GB and the disk about 2.7 GB.
#
# With STORE set (an sshfs target such as user@storage-host:/path), the
# mount phase keeps all of the build's files in an ext4 image on that host,
# loop-mounted here, and pack writes the disk there too; only the proving's
# memory and CPU are used on this machine. Copy the disk to
# /srv/kax/runner/rattle.sqfs afterwards: the runner wants it on its own
# filesystem.
set -euo pipefail
S=/srv/kax/runner/rattle-stage
STORE_DIR=/mnt/kax-store
OUT=${OUT:-/srv/kax/runner/rattle.sqfs.new}
if [ -n "${STORE:-}" ]; then OUT=${OUT_STORE:-$STORE_DIR/rattle.sqfs.new}; fi
OPT=$S/disk/opt
SRC=${RATTLE_SRC:?set RATTLE_SRC to the folder holding rattle/, antt/ and x86-model/}
HERE=$(cd "$(dirname "$0")" && pwd)
ROOTFS=/srv/kax/runner/rootfs.ext4
CH=$S/chroot

mount_chroot() {
  mkdir -p $S/ro $S/up $S/wk $CH $S/work
  mountpoint -q $S/ro || mount -o loop,ro $ROOTFS $S/ro
  mountpoint -q $CH || mount -t overlay overlay -o lowerdir=$S/ro,upperdir=$S/up,workdir=$S/wk $CH
  mountpoint -q $CH/opt/rattle || mount --bind $OPT $CH/opt/rattle
  mountpoint -q $CH/work || mount --bind $S/work $CH/work
  mountpoint -q $CH/proc || mount -t proc proc $CH/proc
  mountpoint -q $CH/dev || mount -t devtmpfs devtmpfs $CH/dev
  mountpoint -q $CH/tmp || mount -t tmpfs -o size=2g,mode=1777 tmpfs $CH/tmp
  cp /etc/resolv.conf $CH/etc/resolv.conf
}

umount_chroot() {
  for m in $CH/tmp $CH/dev $CH/proc $CH/work $CH/opt/rattle $CH $S/ro; do
    if mountpoint -q $m; then umount $m || umount -l $m; fi
  done
}

# The job's environment, as run_init.py gives a Rattle job.
in_chroot() {
  local dir=$1; shift
  chroot --userspec=1000:1000 $CH /usr/bin/env -i \
    PATH=/opt/rattle/bin:/opt/py/bin:/usr/local/bin:/usr/bin:/bin HOME=/work/home USER=builder LANG=C.UTF-8 \
    TERM=dumb TMPDIR=/work/.rattle/tmp KAX_RUNNER=1 /bin/sh -c "cd $dir && $*"
}

case "${1:-}" in
mount)
  : "${STORE:?set STORE to user@host:/path}"
  mkdir -p $STORE_DIR $S
  mountpoint -q $STORE_DIR || sshfs "$STORE" $STORE_DIR \
    -o reconnect,ServerAliveInterval=15,ServerAliveCountMax=8${SSHFS_OPTS:+,$SSHFS_OPTS}
  [ -e $STORE_DIR/rattle-stage.img ] || { truncate -s 80G $STORE_DIR/rattle-stage.img; mkfs.ext4 -q -F -m 0 $STORE_DIR/rattle-stage.img; }
  mountpoint -q $S || mount -o loop $STORE_DIR/rattle-stage.img $S
  df -h $S | tail -1
  ;;
umount)
  umount_chroot
  if mountpoint -q $S; then umount $S; fi
  if mountpoint -q $STORE_DIR; then umount $STORE_DIR; fi
  ;;
stage)
  [ -x "${BAZEL_BIN:-}" ] || { echo "set BAZEL_BIN to bazel 9.3.1"; exit 2; }
  "$BAZEL_BIN" --version | grep -qx 'bazel 9.3.1'
  rm -rf $S/disk $S/work $S/up $S/wk $S/ro $CH
  mkdir -p $OPT/src $OPT/bin $OPT/libexec $S/work/project/prog/src $S/work/home $S/work/.rattle/tmp
  tar -C $SRC --exclude=.git --exclude='rattle/build/cargo' --exclude='rattle/bazel-*' --exclude='antt/target' \
      --exclude='rattle/bootstrap-resume.sh' -cf - rattle antt x86-model LICENSE NOTICE | tar -C $OPT/src -xf -
  install -m 755 "$BAZEL_BIN" $OPT/libexec/bazel
  cat > $OPT/bin/bazel <<'EOF'
#!/bin/sh
# Bazel for Rattle on a build machine: no server, its output in /work/.bazel
# over the disk's proved libraries, and no network.
exec /opt/rattle/libexec/bazel --batch --output_user_root=/work/.bazel --bazelrc=/opt/rattle/bazelrc "$@"
EOF
  chmod 755 $OPT/bin/bazel
  cat > $OPT/bazelrc <<'EOF'
common --repository_cache=/work/.bazel/repos
common --lockfile_mode=update
# The build machines have no network, not even loopback; Bazel's network
# usage collector fails on that.
common --experimental_collect_system_network_usage=false
build --spawn_strategy=local
build --incompatible_strict_action_env
build --curses=no --color=no --show_progress_rate_limit=15
EOF
  # the Rattle starter crate, which proves Rattle's core library, and below it
  # Rattle's word_frequency program, which proves std
  cp -r $HERE/rattle-warm/. $S/work/project/
  cp $SRC/rattle/tests/first_programs/word_frequency/src/main.rt $S/work/project/prog/src/
  cat > $S/work/project/prog/BUILD.bazel <<'EOF'
load("@rattle//bazel:rules.bzl", "rattle_binary")

rattle_binary(
    name = "word_frequency",
    deps = ["@rattle//library/std"],
)
EOF
  cat > $S/work/project/MODULE.bazel <<'EOF'
module(name = "project")

bazel_dep(name = "rattle")
local_path_override(
    module_name = "rattle",
    path = "/opt/rattle/src/rattle",
)
EOF
  chown -R 1000:1000 $S/disk $S/work
  du -sh $OPT/*
  ;;
build)
  mount_chroot
  trap umount_chroot EXIT
  in_chroot /work/project "bazel build //... && echo PREWARM-OK"
  ;;
pack)
  umount_chroot
  cp $S/work/project/MODULE.bazel.lock $OPT/MODULE.bazel.lock
  rm -rf $S/disk/bazel && mv $S/work/.bazel $S/disk/bazel
  # the job's own server logs and command profiles are not part of the disk
  find $S/disk/bazel -maxdepth 2 \( -name 'java.log*' -o -name 'command*.profile.gz' \) -delete
  chown -R 1000:1000 $S/disk
  du -sh $S/disk/bazel
  rm -f "$OUT"
  mksquashfs $S/disk "$OUT" -comp "${COMP:-gzip}" -noappend -quiet
  ls -l "$OUT"
  ;;
clean)
  umount_chroot
  if mountpoint -q $S; then rm -rf $S/disk $S/work $S/up $S/wk; else rm -rf $S; fi
  ;;
*) echo "usage: $0 mount|stage|build|pack|umount|clean"; exit 2 ;;
esac
