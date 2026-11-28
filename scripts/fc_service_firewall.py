#!/usr/bin/python3
"""The firewall rules that isolate KAX service machines, generated from the
roster. Installed root-owned as /usr/local/sbin/kax-fc-service-rules by
fc_host_setup.sh and run by kax-fc-net (root); it only prints.

  kax-fc-service-rules <roster.json> <tap-count> rules4|rules6|state

A service machine listens for traffic that comes from outside its own trust,
so its guest may open no connection of its own: not to this host, not to
another machine, not to the gateway. Each service machine's tap gets one
jump out of the KAX-FC-GUARD chain, which kax-fc-net hooks first in INPUT
(guest -> this host) and FORWARD (guest -> anything else on the bridge):

  closed  replies to connections the HOST opened (the manager's forwarder),
          and nothing else
  llm     the same, plus new TCP connections to the LLM gateway; only for a
          machine created with --service-llm

Rules match the tap device (physdev), not an address: a guest is root in its
own kernel and can claim any IP or MAC, but it cannot change which tap its
frames arrive on. A packet from a service tap that claims any source address
but the slot's own is dropped before anything else, so a guest that answers
ARP for the gateway's address cannot complete a handshake with another
machine in the gateway's name. Over IPv6 a service tap is dropped outright.

`state` prints one "<tap> <mode>" line per service tap. kax-fc-net writes it
to /run/kax-fc-net.state AFTER the rules are in place, and the manager will
not start a service machine whose tap is not listed there with the mode its
roster entry asks for.
"""
import json
import os
import re
import sys

TAP_PREFIX = os.environ.get("KAX_FC_TAP_PREFIX", "kaxtap")
GATEWAY_IP = os.environ.get("KAX_GATEWAY_TENANT_IP", "172.19.0.250")
GATEWAY_PORT = os.environ.get("KAX_GATEWAY_PORT", "4000")
IP_BASE = os.environ.get("KAX_FC_IP_BASE", "172.19.100.0")


def tap_ip(tap):
    """The one address a slot's guest is given (fc_backend.slot_ip)."""
    slot = int(tap[len(TAP_PREFIX):])
    a, b, c, d = (int(x) for x in IP_BASE.split("."))
    n = (a << 24 | b << 16 | c << 8 | d) + slot + 1
    return f"{n >> 24 & 255}.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"


def service_taps(roster, taps):
    """{tap: "closed" | "llm"} for every service machine with a valid slot.
    If two entries claim one slot the stricter mode wins."""
    out = {}
    for entry in roster.values() if isinstance(roster, dict) else []:
        if not isinstance(entry, dict) or entry.get("runtime") != "firecracker":
            continue
        svc = entry.get("service")
        slot = entry.get("slot")
        if not isinstance(svc, dict) or isinstance(slot, bool) or not isinstance(slot, int):
            continue
        if not 0 <= slot < taps:
            continue
        tap = f"{TAP_PREFIX}{slot}"
        mode = "llm" if svc.get("llm") is True else "closed"
        out[tap] = "closed" if out.get(tap) == "closed" else mode
    return dict(sorted(out.items()))


def rules4(modes, gateway_ip=None, gateway_port=None):
    """iptables-restore --noflush input. Naming a chain flushes it, so the
    whole set is replaced in one commit and there is no moment without it."""
    gateway_ip, gateway_port = gateway_ip or GATEWAY_IP, gateway_port or GATEWAY_PORT
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", gateway_ip) or not re.fullmatch(r"\d{1,5}", str(gateway_port)):
        raise ValueError("bad gateway address")
    lines = [
        "*filter",
        ":KAX-FC-GUARD - [0:0]",
        ":KAX-FC-SVC - [0:0]",
        ":KAX-FC-SVC-LLM - [0:0]",
        "-A KAX-FC-SVC -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        "-A KAX-FC-SVC -j DROP",
        "-A KAX-FC-SVC-LLM -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        f"-A KAX-FC-SVC-LLM -p tcp -d {gateway_ip} --dport {gateway_port} -j ACCEPT",
        "-A KAX-FC-SVC-LLM -j DROP",
    ]
    for tap, mode in modes.items():
        chain = "KAX-FC-SVC-LLM" if mode == "llm" else "KAX-FC-SVC"
        lines.append(f"-A KAX-FC-GUARD -m physdev --physdev-in {tap} ! -s {tap_ip(tap)} -j DROP")
        lines.append(f"-A KAX-FC-GUARD -m physdev --physdev-in {tap} -j {chain}")
    return "\n".join(lines + ["COMMIT"]) + "\n"


def rules6(modes):
    lines = ["*filter", ":KAX-FC-GUARD - [0:0]"]
    for tap in modes:
        lines.append(f"-A KAX-FC-GUARD -m physdev --physdev-in {tap} -j DROP")
    return "\n".join(lines + ["COMMIT"]) + "\n"


def state(modes):
    return "".join(f"{tap} {mode}\n" for tap, mode in modes.items())


def main(argv):
    if len(argv) != 4 or argv[3] not in ("rules4", "rules6", "state"):
        sys.stderr.write("usage: kax-fc-service-rules <roster.json> <tap-count> rules4|rules6|state\n")
        return 2
    try:
        with open(argv[1]) as f:
            roster = json.load(f)
    except FileNotFoundError:
        roster = {}
    # A roster that exists but does not parse is an error, not "no service
    # machines": printing an empty rule set would open every service tap.
    modes = service_taps(roster, int(argv[2]))
    sys.stdout.write({"rules4": rules4, "rules6": rules6, "state": state}[argv[3]](modes))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
