"""Creating and isolating a service machine — fakes only: no docker, no
firecracker, no gateway, no iptables. Run: python -m pytest tests/test_service_create.py
Covers: the roster entry create_machine.py records (exact shape), created
stopped, no LLM key unless asked, firecracker only; the guest env file; the
firewall rule set generated from a roster (a service tap may answer the host
and open nothing; the gateway only with llm; matched by tap, never by
address); the manager's reading of a roster entry; service_ctl's roster
edits; and the fc_backend pieces (rootfs per image, the control request).
"""
import json
import os
import socket
import sys
import tempfile
import threading

BASE = tempfile.mkdtemp()
os.environ["KAX_BASE"] = BASE
os.makedirs(os.path.join(BASE, "manager"), exist_ok=True)
if not os.path.exists(os.path.join(BASE, "manager", "trusted_keys.json")):
    json.dump({}, open(os.path.join(BASE, "manager", "trusted_keys.json"), "w"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import create_machine  # noqa: E402
import fc_backend  # noqa: E402
import fc_service_firewall  # noqa: E402
import manager  # noqa: E402
import service_ctl  # noqa: E402


class Host:
    """A host directory and the three things provision() reaches outside it."""

    def __init__(self, monkeypatch, roster=None):
        self.base = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.base, "manager"))
        self.roster_path = os.path.join(self.base, "manager", "roster.json")
        if roster is not None:
            json.dump(roster, open(self.roster_path, "w"))
        self.created, self.minted = [], []
        monkeypatch.setattr(create_machine, "BASE", self.base)
        monkeypatch.setattr(create_machine, "ROSTER_PATH", self.roster_path)
        monkeypatch.setattr(create_machine.subprocess, "run",
                            lambda *a, **k: type("R", (), {"returncode": 1})())    # docker inspect: no such container
        monkeypatch.setattr(create_machine, "mint_key", lambda mid, *a: self.minted.append(mid) or "sk-test-virtual-key")
        monkeypatch.setattr(fc_backend, "create", self.create)

    def create(self, mid, slot, env, vcpus=1, mem_mib=1024, home_size=None, rootfs=None):
        self.created.append({"mid": mid, "slot": slot, "env": env, "vcpus": vcpus, "mem_mib": mem_mib,
                             "home_size": home_size, "rootfs": rootfs})
        return {"runtime": "firecracker", "slot": slot, "vcpus": int(vcpus), "mem_mib": int(mem_mib)}

    def roster(self):
        return json.load(open(self.roster_path))


SCADA = {"cmd": '["/usr/local/bin/node", "app/dist/index.js"]', "port": 5000, "image": "node22",
         "health": "/api/health", "env": {"PORT": "5000", "HOST": "0.0.0.0", "NODE_ENV": "production"}}


def test_roster_entry_shape(monkeypatch):
    h = Host(monkeypatch, {"agent001": {}, "vm-a": {"runtime": "firecracker", "slot": 0}})
    key = create_machine.provision("plant7-scada", runtime="firecracker", memory="768m", service=SCADA, disk="4G")
    assert key is None and h.minted == []                      # no LLM key unless asked
    assert h.roster()["plant7-scada"] == {
        "runtime": "firecracker", "slot": 1, "vcpus": 1, "mem_mib": 768,
        "service": {"name": "plant7-scada", "cmd": ["/usr/local/bin/node", "app/dist/index.js"],
                    "port": 5000, "host_port": 18001, "image": "node22", "health": "/api/health",
                    "llm": False, "stopped": True}}
    assert h.roster()["agent001"] == {} and h.roster()["vm-a"] == {"runtime": "firecracker", "slot": 0}
    made = h.created[0]
    assert made["home_size"] == "4G" and made["mem_mib"] == 768
    assert made["rootfs"].replace("\\", "/").endswith("/fc/services/node22.ext4")
    assert made["env"] == {"PORT": "5000", "HOST": "0.0.0.0", "NODE_ENV": "production",
                           "KAX_AGENT_ID": "plant7-scada", "KAX_SERVICE_NAME": "plant7-scada",
                           "KAX_SERVICE_CMD": '["/usr/local/bin/node", "app/dist/index.js"]'}
    # the host home it builds the disk from holds the service's data dir and no mailbox
    home = os.path.join(h.base, "machines", "plant7-scada", "home")
    assert os.listdir(home) == ["data"]


def test_second_service_and_the_shared_rootfs(monkeypatch):
    h = Host(monkeypatch, {"plant7-scada": {"runtime": "firecracker", "slot": 0,
                                            "service": {"host_port": 18000}}})
    create_machine.provision("plant7-esco", runtime="firecracker", service={
        "cmd": "/usr/local/bin/python3 /usr/local/bin/static_server.py", "port": 8080, "name": "esco"})
    e = h.roster()["plant7-esco"]
    assert e["slot"] == 1 and e["service"]["host_port"] == 18001 and e["service"]["name"] == "esco"
    assert e["service"]["cmd"] == ["/usr/local/bin/python3", "/usr/local/bin/static_server.py"]
    assert e["service"]["image"] is None and h.created[0]["rootfs"] == fc_backend.ROOTFS


def test_llm_key_only_when_asked(monkeypatch):
    h = Host(monkeypatch, {})
    key = create_machine.provision("svc-llm", runtime="firecracker", service=dict(SCADA, llm=True))
    assert key == "sk-test-virtual-key" and h.minted == ["svc-llm"]
    assert h.roster()["svc-llm"]["service"]["llm"] is True
    env = h.created[0]["env"]
    assert env["KAX_API_KEY"] == "sk-test-virtual-key" and env["KAX_GATEWAY"].endswith(":4000/v1")
    assert "sk-test-virtual-key" not in json.dumps(h.roster())   # the key is on the disk, never in the roster


def test_refusals(monkeypatch):
    h = Host(monkeypatch, {"other": {"runtime": "firecracker", "slot": 0, "service": {"host_port": 18044}}})
    for kw in (dict(runtime="runsc", service=SCADA),                               # containers cannot be services
               dict(runtime="runc", service=SCADA),
               dict(runtime="firecracker", service=dict(SCADA, port=0)),
               dict(runtime="firecracker", service=dict(SCADA, cmd="[]")),
               dict(runtime="firecracker", service=dict(SCADA, image="../../etc")),
               dict(runtime="firecracker", service=dict(SCADA, host_port=18044)),   # held by another machine
               dict(runtime="firecracker", service=dict(SCADA, env={"KAX_SERVICE_CMD": "sh"})),
               dict(runtime="firecracker", service=dict(SCADA, env={"A": "x\ny"}))):
        try:
            create_machine.provision("plant7-scada", **kw)
            assert False, f"accepted {kw}"
        except ValueError:
            pass
    assert h.created == [] and "plant7-scada" not in h.roster()


def test_an_ordinary_machine_is_created_as_before(monkeypatch):
    h = Host(monkeypatch, {})
    key = create_machine.provision("vm-plain", runtime="firecracker")
    assert key == "sk-test-virtual-key"
    assert h.roster() == {"vm-plain": {"runtime": "firecracker", "slot": 0, "vcpus": 1, "mem_mib": 1024}}
    assert h.created[0]["rootfs"] is None and "KAX_SERVICE_CMD" not in h.created[0]["env"]
    home = os.path.join(h.base, "machines", "vm-plain", "home")
    assert {"inbox", "outbox", "memory"} <= set(os.listdir(home))


# ---------------------------------------------------------------- firewall rules

ROSTER = {
    "agent001": {},
    "vm-a": {"runtime": "firecracker", "slot": 0},
    "plant7-scada": {"runtime": "firecracker", "slot": 3, "service": {"port": 5000, "llm": False}},
    "svc-llm": {"runtime": "firecracker", "slot": 5, "service": {"port": 80, "llm": True}},
    "bad-slot": {"runtime": "firecracker", "slot": 99, "service": {"port": 80}},
    "bool-slot": {"runtime": "firecracker", "slot": True, "service": {"port": 80}},
    "container-with-block": {"service": {"port": 80}},
    "junk": None,
}


def test_only_service_taps_get_rules():
    modes = fc_service_firewall.service_taps(ROSTER, 16)
    assert modes == {"kaxtap3": "closed", "kaxtap5": "llm"}          # vm-a's tap 0 is untouched
    assert fc_service_firewall.state(modes) == "kaxtap3 closed\nkaxtap5 llm\n"
    # two entries on one slot: the stricter mode wins whichever comes first
    for order in (("a", "b"), ("b", "a")):
        both = {"a": {"runtime": "firecracker", "slot": 2, "service": {"llm": True}},
                "b": {"runtime": "firecracker", "slot": 2, "service": {}}}
        assert fc_service_firewall.service_taps({k: both[k] for k in order}, 16) == {"kaxtap2": "closed"}
    assert fc_service_firewall.service_taps({}, 16) == {} and fc_service_firewall.service_taps([], 16) == {}


def test_a_service_guest_can_answer_and_open_nothing():
    text = fc_service_firewall.rules4(fc_service_firewall.service_taps(ROSTER, 16))
    lines = text.splitlines()
    assert lines[0] == "*filter" and lines[-1] == "COMMIT" and text.endswith("\n")
    closed = [ln for ln in lines if ln.startswith("-A KAX-FC-SVC ")]
    # the whole chain: replies to what the host opened, then drop. No other accept.
    assert closed == ["-A KAX-FC-SVC -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
                      "-A KAX-FC-SVC -j DROP"]
    llm = [ln for ln in lines if ln.startswith("-A KAX-FC-SVC-LLM ")]
    assert llm == ["-A KAX-FC-SVC-LLM -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
                   "-A KAX-FC-SVC-LLM -p tcp -d 172.19.0.250 --dport 4000 -j ACCEPT",
                   "-A KAX-FC-SVC-LLM -j DROP"]
    guard = [ln for ln in lines if ln.startswith("-A KAX-FC-GUARD ")]
    assert guard == ["-A KAX-FC-GUARD -m physdev --physdev-in kaxtap3 ! -s 172.19.100.4 -j DROP",
                     "-A KAX-FC-GUARD -m physdev --physdev-in kaxtap3 -j KAX-FC-SVC",
                     "-A KAX-FC-GUARD -m physdev --physdev-in kaxtap5 ! -s 172.19.100.6 -j DROP",
                     "-A KAX-FC-GUARD -m physdev --physdev-in kaxtap5 -j KAX-FC-SVC-LLM"]
    # Every rule is matched by the tap a frame arrives on: a guest can forge
    # an address, not that. The address only narrows (a forged source is
    # dropped first), it never admits.
    assert all("--physdev-in kaxtap" in ln for ln in guard) and "--mac-source" not in text
    assert [ln for ln in lines if " -s " in ln and not ln.endswith("-j DROP")] == []
    assert fc_service_firewall.tap_ip("kaxtap3") == fc_backend.slot_ip(3)
    assert fc_service_firewall.tap_ip("kaxtap15") == fc_backend.slot_ip(15)
    # the three chains are declared, which is what makes --noflush replace them whole
    assert [ln for ln in lines if ln.startswith(":")] == [
        ":KAX-FC-GUARD - [0:0]", ":KAX-FC-SVC - [0:0]", ":KAX-FC-SVC-LLM - [0:0]"]


def test_ipv6_is_dropped_outright_and_no_services_means_an_empty_guard():
    six = fc_service_firewall.rules6(fc_service_firewall.service_taps(ROSTER, 16)).splitlines()
    assert six == ["*filter", ":KAX-FC-GUARD - [0:0]",
                   "-A KAX-FC-GUARD -m physdev --physdev-in kaxtap3 -j DROP",
                   "-A KAX-FC-GUARD -m physdev --physdev-in kaxtap5 -j DROP", "COMMIT"]
    none = fc_service_firewall.rules4({})
    assert "KAX-FC-GUARD -m" not in none and fc_service_firewall.state({}) == ""


def test_a_broken_roster_is_an_error_not_an_empty_rule_set(capsys):
    d = tempfile.mkdtemp()
    bad = os.path.join(d, "roster.json")
    open(bad, "w").write("{ torn")
    try:
        fc_service_firewall.main(["x", bad, "16", "rules4"])
        assert False, "a roster that does not parse must not print rules"
    except ValueError:
        pass
    assert capsys.readouterr().out == ""
    assert fc_service_firewall.main(["x", os.path.join(d, "missing.json"), "16", "state"]) == 0
    assert fc_service_firewall.main(["x", bad, "16", "open-everything"]) == 2


def test_host_setup_hooks_the_guard_first_and_writes_state_last():
    src = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "fc_host_setup.sh"), encoding="utf-8").read()
    for chain in ("INPUT", "FORWARD"):
        assert f"guard_first iptables {chain}" in src and f"guard_first ip6tables {chain}" in src
    assert "guard_first iptables DOCKER-USER" in src
    assert '"$ipt" -I "$chain" 1 -j KAX-FC-GUARD' in src
    assert src.index("iptables-restore --noflush") < src.index('mv -f "$STATE.tmp" "$STATE"')
    assert "install -m 755 -o root -g root" in src and "/usr/local/sbin/kax-fc-service-rules" in src


# ---------------------------------------------------------------- manager glue

def test_manager_reads_a_service_entry():
    manager.entries["svc-x"] = {"runtime": "firecracker", "slot": 3, "service": {"port": 5000, "host_port": 18003}}
    manager.entries["plain-vm"] = {"runtime": "firecracker", "slot": 4}
    manager.entries["box"] = {"service": {"port": 1}}             # a block on a container is ignored
    try:
        assert manager.is_service("svc-x")
        assert not manager.is_service("plain-vm") and not manager.is_service("box")
        assert not manager.is_service("nobody")
    finally:
        for m in ("svc-x", "plain-vm", "box"):
            manager.entries.pop(m, None)


def test_manager_holds_a_service_without_its_firewall(monkeypatch):
    d = tempfile.mkdtemp()
    state = os.path.join(d, "state")
    monkeypatch.setattr(manager.service, "FIREWALL_STATE", state)
    monkeypatch.setattr(manager.fc_backend, "fc_dir", lambda mid: os.path.join(d, mid))
    entry = {"runtime": "firecracker", "slot": 3, "service": {"port": 5000, "host_port": 18003, "llm": False}}
    assert manager.service_hold("svc-x", entry) == "firewall_not_applied"      # no state file: fail closed
    open(state, "w").write("kaxtap3 llm\n")
    assert manager.service_hold("svc-x", entry) == "firewall_not_applied"      # wider than asked: still no
    open(state, "w").write("kaxtap3 closed\n")
    assert manager.service_hold("svc-x", entry) is None
    os.makedirs(os.path.join(d, "svc-x"))
    open(os.path.join(d, "svc-x", "install.lock"), "w").write("1")
    assert manager.service_hold("svc-x", entry) == "install_in_progress"


def test_the_runtime_debit_row_is_the_hibernate_row(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setattr(manager, "WALLETS_PATH", os.path.join(d, "wallets.json"))
    monkeypatch.setattr(manager, "LEDGER", os.path.join(d, "ledger.jsonl"))
    monkeypatch.setattr(manager, "pending_events", [])
    w = manager.Wallets()
    w.apply("plant7-scada", 2_000_000, "grant")
    # exactly what manager.main() passes the supervisor as `debit`
    w.apply("plant7-scada", manager.debit_for_runtime(60.0), "runtime", runtime_s=60.0)
    row = json.loads(open(os.path.join(d, "ledger.jsonl")).read().splitlines()[-1])
    assert set(row) == {"ts", "machine", "host", "event", "reason", "minor", "balance_minor", "runtime_s", "chain"}
    assert (row["event"], row["reason"], row["runtime_s"]) == ("debit", "runtime", 60.0)
    assert row["minor"] == -round(60 / 3600 * manager.PRICING["runtime_credits_per_hour"] * 1_000_000)
    assert row["balance_minor"] == 2_000_000 + row["minor"]


# ---------------------------------------------------------------- service_ctl

def test_service_ctl_stop_and_start_edit_only_the_mark(monkeypatch):
    d = tempfile.mkdtemp()
    path = os.path.join(d, "roster.json")
    roster = {"agent001": {}, "plain-vm": {"runtime": "firecracker", "slot": 0},
              "svc-x": {"runtime": "firecracker", "slot": 1, "vcpus": 1, "mem_mib": 512,
                        "service": {"name": "svc-x", "cmd": ["x"], "port": 80, "host_port": 18001, "stopped": True}}}
    json.dump(roster, open(path, "w"))
    monkeypatch.setattr(service_ctl, "ROSTER_PATH", path)
    assert service_ctl.set_stopped("svc-x", True) is False                    # already stopped
    assert service_ctl.set_stopped("svc-x", False) is True
    now = json.load(open(path))
    assert "stopped" not in now["svc-x"]["service"]
    del roster["svc-x"]["service"]["stopped"]
    assert now == roster                                                      # nothing else moved
    assert service_ctl.set_stopped("svc-x", True) is True
    assert json.load(open(path))["svc-x"]["service"]["stopped"] is True
    for not_a_service in ("agent001", "plain-vm", "ghost"):
        try:
            service_ctl.set_stopped(not_a_service, True)
            assert False
        except SystemExit:
            pass


# ---------------------------------------------------------------- fc_backend

def test_service_rootfs_and_config():
    assert fc_backend.service_rootfs(None) == fc_backend.ROOTFS
    assert fc_backend.service_rootfs("node22").replace("\\", "/").endswith("/fc/services/node22.ext4")
    path = fc_backend.write_config("svc-cfg", 2, vcpus=1, mem_mib=512, rootfs=fc_backend.service_rootfs("node22"))
    cfg = json.load(open(path))
    root, home = cfg["drives"]
    assert root["path_on_host"].replace("\\", "/").endswith("/fc/services/node22.ext4")
    assert root["is_read_only"] and root["is_root_device"] and not home["is_read_only"]
    # an ordinary machine's config still names the shared rootfs
    plain = json.load(open(fc_backend.write_config("vm-cfg", 4)))
    assert plain["drives"][0]["path_on_host"] == fc_backend.ROOTFS


def test_control_request_round_trip(monkeypatch):
    host, guest = socket.socketpair()
    seen = []

    def fake_agent():
        f = guest.makefile("rb")
        seen.append(json.loads(f.readline()))
        guest.sendall(b'{"ok": "service_status", "status": {"state": "running"}}\n')
        f.close()

    t = threading.Thread(target=fake_agent)
    t.start()
    monkeypatch.setattr(fc_backend, "vsock_open", lambda uds, role, timeout=2: (host, host.makefile("rb")))
    got = fc_backend.control("svc-x", {"req": "service_status"}, timeout=5)
    t.join(5)
    guest.close()
    assert seen == [{"req": "service_status"}]
    assert got == {"ok": "service_status", "status": {"state": "running"}}
