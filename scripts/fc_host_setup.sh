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
EOF
chmod 755 /usr/local/sbin/kax-fc-net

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
