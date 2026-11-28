#!/bin/bash
# One-time root setup for Firecracker machines on a KAX host (Debian 13).
# Idempotent. Run: sudo bash fc_host_setup.sh [kax-user] [tap-count]
#
# What it does:
#   - puts the KAX user in the kvm group (Firecracker opens /dev/kvm as that user)
#   - installs the upstream firecracker + jailer release binaries
#   - loads vhost_vsock + tun now and at boot
#   - creates a persistent pool of tap devices owned by the KAX user and
#     attached to the kax-tenants docker bridge, via a systemd unit that
#     re-runs after docker (the bridge is docker's; taps must re-join it)
#   - lets machines survive a manager restart (KillMode=process)
#   - isolates each service machine's tap: its guest may answer the host and
#     open nothing (kax-fc-net + kax-fc-service-rules, docs/SERVICE-MACHINES.md)
set -euo pipefail

KAX_USER="${1:-nick}"
TAPS="${2:-16}"
FC_VERSION="${FC_VERSION:-v1.16.1}"
NETWORK="${KAX_TENANT_NETWORK:-kax-tenants}"
ARCH=x86_64

echo "== kvm group"
usermod -aG kvm "$KAX_USER"
ls -la /dev/kvm

echo "== firecracker $FC_VERSION"
if ! /usr/local/bin/firecracker --version 2>/dev/null | grep -q "${FC_VERSION#v}"; then
  tmp=$(mktemp -d)
  curl -fsSL -o "$tmp/fc.tgz" \
    "https://github.com/firecracker-microvm/firecracker/releases/download/${FC_VERSION}/firecracker-${FC_VERSION}-${ARCH}.tgz"
  tar -xzf "$tmp/fc.tgz" -C "$tmp"
  install -m 755 "$tmp/release-${FC_VERSION}-${ARCH}/firecracker-${FC_VERSION}-${ARCH}" /usr/local/bin/firecracker
  install -m 755 "$tmp/release-${FC_VERSION}-${ARCH}/jailer-${FC_VERSION}-${ARCH}" /usr/local/bin/jailer
  rm -rf "$tmp"
fi
/usr/local/bin/firecracker --version | head -1

echo "== kernel modules"
modprobe vhost_vsock
modprobe tun
printf 'vhost_vsock\ntun\n' > /etc/modules-load.d/kax-firecracker.conf
ls -la /dev/vhost-vsock
# the KAX user must open /dev/vhost-vsock for the vsock device (root:kvm 0660)
chgrp kvm /dev/vhost-vsock && chmod 0660 /dev/vhost-vsock
cat > /etc/udev/rules.d/90-kax-vhost-vsock.rules <<EOF
KERNEL=="vhost-vsock", GROUP="kvm", MODE="0660"
EOF

echo "== tap pool helper"
cat > /usr/local/sbin/kax-fc-net <<'EOF'
#!/bin/bash
# Create/refresh the Firecracker tap pool on the kax-tenants docker bridge.
# Taps are persistent and owned by the KAX user, so the manager can hand one
# to an unprivileged firecracker process without sudo.
set -euo pipefail
KAX_USER="${KAX_USER:-nick}"
TAPS="${TAPS:-16}"
NETWORK="${KAX_TENANT_NETWORK:-kax-tenants}"
id=$(docker network inspect -f '{{.Id}}' "$NETWORK")
br="br-${id:0:12}"
ip link show "$br" >/dev/null
for i in $(seq 0 $((TAPS - 1))); do
  tap="kaxtap$i"
  ip link show "$tap" >/dev/null 2>&1 || ip tuntap add dev "$tap" mode tap user "$KAX_USER" group "$KAX_USER"
  ip link set "$tap" master "$br"
  ip link set "$tap" up
done
# bridged frames traverse iptables FORWARD here (bridge-nf-call-iptables=1);
# make sure intra-bridge traffic is accepted for this bridge
iptables -C FORWARD -i "$br" -o "$br" -j ACCEPT 2>/dev/null || iptables -I FORWARD 1 -i "$br" -o "$br" -j ACCEPT
echo "tap pool: $TAPS taps on $br ($NETWORK)"

# Service machines (docs/SERVICE-MACHINES.md): a guest that serves traffic may
# open no connection of its own. kax-fc-service-rules turns the roster into
# one rule per service tap; the KAX-FC-GUARD chain it fills is hooked first in
# INPUT (guest -> this host), FORWARD (guest -> the rest of the bridge) and
# DOCKER-USER (still first after docker re-inserts its own chains above ours).
# Re-run this unit after creating or removing a service machine:
#   sudo systemctl restart kax-fc-net
ROSTER="${KAX_BASE:-/srv/kax}/manager/roster.json"
RULES=/usr/local/sbin/kax-fc-service-rules
STATE=/run/kax-fc-net.state
guard_first() {
  # $1 = iptables | ip6tables, $2 = chain. Line 1 of -S is the chain's own
  # declaration, so line 2 is its first rule and line N is rule N-1.
  local ipt="$1" chain="$2" n
  if [ "$("$ipt" -S "$chain" | sed -n 2p)" != "-A $chain -j KAX-FC-GUARD" ]; then
    "$ipt" -I "$chain" 1 -j KAX-FC-GUARD
  fi
  for n in $("$ipt" -S "$chain" | awk -v want="-A $chain -j KAX-FC-GUARD" 'NR > 2 && $0 == want { print NR - 1 }' | sort -rn); do
    "$ipt" -D "$chain" "$n"
  done
}
state="$("$RULES" "$ROSTER" "$TAPS" state)"
v4="$("$RULES" "$ROSTER" "$TAPS" rules4)"
v6="$("$RULES" "$ROSTER" "$TAPS" rules6)"
if [ -n "$state" ] && [ "$(cat /proc/sys/net/bridge/bridge-nf-call-iptables 2>/dev/null)" != "1" ]; then
  # Without it bridged frames never reach these chains and every rule below
  # would match nothing. Leave no state file: the manager then starts none.
  rm -f "$STATE"
  echo "bridge-nf-call-iptables is not 1: service machines cannot be isolated" >&2
  exit 1
fi
printf '%s\n' "$v4" | iptables-restore --noflush
guard_first iptables INPUT
guard_first iptables FORWARD
if iptables -S DOCKER-USER >/dev/null 2>&1; then guard_first iptables DOCKER-USER; fi
if command -v ip6tables-restore >/dev/null 2>&1 && ip6tables -S INPUT >/dev/null 2>&1; then
  printf '%s\n' "$v6" | ip6tables-restore --noflush
  guard_first ip6tables INPUT
  guard_first ip6tables FORWARD
  if ip6tables -S DOCKER-USER >/dev/null 2>&1; then guard_first ip6tables DOCKER-USER; fi
else
  echo "ip6tables not usable here: no IPv6 guard applied (fine if this host has no IPv6)"
fi
# Written last and whole: the manager reads it as "these taps are isolated".
if [ -n "$state" ]; then printf '%s\n' "$state"; fi > "$STATE.tmp"
mv -f "$STATE.tmp" "$STATE"
echo "service taps isolated: $(tr '\n' ' ' < "$STATE")"
EOF
chmod 755 /usr/local/sbin/kax-fc-net
# The rule generator kax-fc-net runs as root: a root-owned copy, so the KAX
# user cannot change what root executes by editing the checkout.
HERE="$(cd "$(dirname "$0")" && pwd)"
install -m 755 -o root -g root "$HERE/fc_service_firewall.py" /usr/local/sbin/kax-fc-service-rules

cat > /etc/systemd/system/kax-fc-net.service <<EOF
[Unit]
Description=KAX Firecracker tap pool on the tenant bridge
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=KAX_USER=${KAX_USER}
Environment=TAPS=${TAPS}
Environment=KAX_TENANT_NETWORK=${NETWORK}
ExecStart=/usr/local/sbin/kax-fc-net

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now kax-fc-net.service
systemctl --no-pager --lines=3 status kax-fc-net.service || true

echo "== manager: machines survive manager restarts"
if [ -f /etc/systemd/system/kax-manager.service ] && ! grep -q '^KillMode=' /etc/systemd/system/kax-manager.service; then
  sed -i '/^\[Service\]/a KillMode=process' /etc/systemd/system/kax-manager.service
  systemctl daemon-reload
  echo "KillMode=process added to kax-manager.service (takes effect on next restart)"
fi

echo "== summary"
ip -br link | grep -c kaxtap || true
iptables -S FORWARD | grep -m3 "$(docker network inspect -f '{{.Id}}' "$NETWORK" | cut -c1-12)" || true
echo "done. $KAX_USER must re-login (or use sg kvm) to pick up the kvm group."
