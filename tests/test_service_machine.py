"""Service machines, host half (manager/service.py) — fakes only: no
firecracker, no KVM, no bus. Run: python -m pytest tests/test_service_machine.py
Covers: the roster block and what it refuses; billing arithmetic (a full
period before a charge, the remainder at a stop, no second charged twice
across a manager restart, a stepped-back clock charges nothing); the
supervisor (starts what should run, holds what should not and says why once,
suspends at an empty wallet and restarts after a top-up, backs off a VM that
keeps dying, does not charge for a VM found dead at start); the loopback
forwarder against a real local TCP server; the health probe; and the public
status block, which must carry no address and no host port.
"""
import asyncio
import json
import os
import socket
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import service  # noqa: E402


# ---------------------------------------------------------------- roster

def test_service_block_shape():
    b = service.service_block("plant7-scada", '["/usr/local/bin/node","app/dist/index.js"]', 5000, 18003,
                              image="node22", health="/api/health")
    assert b == {"name": "plant7-scada", "cmd": ["/usr/local/bin/node", "app/dist/index.js"],
                 "port": 5000, "host_port": 18003, "image": "node22", "health": "/api/health", "llm": False}
    # a plain string is split like a shell would, and never run by one
    assert service.parse_cmd("python3 static_server.py --x 'a b'") == ["python3", "static_server.py", "--x", "a b"]


def test_service_block_refusals():
    ok = dict(name="svc", cmd=["x"], port=80, host_port=18000)
    for bad in (dict(ok, name="Bad Name"), dict(ok, cmd=[]), dict(ok, cmd=["a", ""]), dict(ok, cmd="[1,2]"),
                dict(ok, port=0), dict(ok, port=70000), dict(ok, port=True), dict(ok, host_port="18000"),
                dict(ok, image="../etc"), dict(ok, health="api/health"), dict(ok, health="/a b"),
                dict(ok, health="/a\r\nX: y")):
        try:
            service.service_block(**bad)
            assert False, f"accepted {bad}"
        except ValueError:
            pass


def test_host_port_follows_the_slot_and_skips_held_ports():
    base = service.HOST_PORT_BASE
    roster = {"a": {}, "b": {"runtime": "firecracker", "slot": 0, "service": {"host_port": base + 2}},
              "c": {"runtime": "firecracker", "slot": 1, "service": {"host_port": base + 3}}}
    assert service.free_host_port(roster, 1) == base + 1
    assert service.free_host_port(roster, 2) == base + 4      # +2 and +3 are held
    assert service.host_ports(roster) == {base + 2, base + 3}


def test_env_file_rules():
    env = service.parse_env("# comment\nPORT=5000\n\nHOST = 0.0.0.0\nEMPTY=\nURL=a=b\n")
    assert env == {"PORT": "5000", "HOST": "0.0.0.0", "EMPTY": "", "URL": "a=b"}
    for bad in ("KAX_SERVICE_CMD=[\"sh\"]", "no equals sign", "1BAD=x", "A B=x"):
        try:
            service.parse_env(bad)
            assert False, f"accepted {bad!r}"
        except ValueError:
            pass


def test_bus_cannot_create_a_service_machine():
    assert service.create_refusal({"type": "machine_create", "machine": "x"}) is None
    assert service.create_refusal({"type": "machine_create", "machine": "x", "service": {}}) \
        == "service_create_is_operator_only"
    assert service.is_service({"runtime": "firecracker", "service": {"port": 1}})
    assert not service.is_service({"runtime": "firecracker"}) and not service.is_service(None)
    assert not service.is_service({"service": "yes"})


# ---------------------------------------------------------------- billing

def test_runtime_due_waits_a_full_period():
    assert service.runtime_due(None, 1000.0) == (0.0, 1000.0)          # first sight: start the clock
    assert service.runtime_due(1000.0, 1059.9) == (0.0, 1000.0)        # not due yet, clock untouched
    assert service.runtime_due(1000.0, 1060.0) == (60.0, 1060.0)
    assert service.runtime_due(1000.0, 1062.04) == (62.0, 1062.0)      # whole tenths; the rest carries over
    assert service.runtime_due(1000.0, 1020.0, final=True) == (20.0, 1020.0)
    assert service.runtime_due(1000.0, 990.0) == (0.0, 990.0)          # the clock stepped back
    assert service.runtime_due(1000.0, 990.0, final=True) == (0.0, 990.0)


def test_runtime_due_never_charges_a_second_twice():
    # Tick every 2 s for an hour with a manager restart in the middle: the
    # sum charged is the time elapsed, to the tenth, whatever the tick phase.
    billed_to, total, t = 5000.0, 0.0, 5000.0
    for i in range(1800):
        t += 2.003
        if i == 900:
            billed_to = json.loads(json.dumps(billed_to))   # what a restart reloads from disk
        secs, billed_to = service.runtime_due(billed_to, t)
        total += secs
    secs, billed_to = service.runtime_due(billed_to, t, final=True)
    total += secs
    assert abs(total - (t - 5000.0)) < 0.1, (total, t - 5000.0)
    assert billed_to <= t


def test_billing_state_survives_a_restart():
    path = os.path.join(tempfile.mkdtemp(), "service_billing.json")
    st = service.BillingState(path)
    assert st.billed_to("m") is None
    st.set("m", 1234.5)
    assert service.BillingState(path).billed_to("m") == 1234.5
    st.set("m", None)
    assert service.BillingState(path).billed_to("m") is None
    open(path, "w").write("{not json")
    assert service.BillingState(path).billed_to("m") is None   # a torn file is an empty one


# ---------------------------------------------------------------- supervisor

class World:
    """Everything the supervisor touches, as plain data."""

    def __init__(self, balance=1_000_000):
        self.t = 10_000.0
        self.running = False
        self.bal = balance
        self.rows, self.debits, self.said, self.calls = [], [], [], []
        self.hold = None
        self.start_fails = False
        self.state = service.BillingState(os.path.join(tempfile.mkdtemp(), "b.json"))
        self.sup = self.supervisor()

    def supervisor(self):
        return service.Supervisor(
            self.state, start=self._start, stop=self._stop, balance=lambda m: self.bal,
            debit=self._debit, ledger=lambda ev, **kw: self.rows.append((ev, kw)),
            hold=lambda m, e: self.hold, log=self.said.append, now=lambda: self.t)

    def _start(self, mid):
        self.calls.append("start")
        if self.start_fails:
            raise RuntimeError("no config")
        self.running = True

    async def _stop(self, mid):
        self.calls.append("stop")
        self.running = False

    def _debit(self, mid, secs):
        self.debits.append(secs)
        self.bal -= round(secs / 3600 * 0.5 * 1_000_000)

    def tick(self, entry=None, dt=2.0):
        self.t += dt
        asyncio.run(self.sup.tick("svc", entry or ENTRY, self.running))


ENTRY = {"runtime": "firecracker", "slot": 3, "service": {"name": "svc", "port": 5000, "host_port": 18003}}
STOPPED = {"runtime": "firecracker", "slot": 3,
           "service": {"name": "svc", "port": 5000, "host_port": 18003, "stopped": True}}


def test_supervisor_starts_and_bills_each_minute():
    w = World()
    w.tick()
    assert w.calls == ["start"] and w.running
    for _ in range(31):       # 62 s of 2 s ticks
        w.tick()
    assert w.debits == [60.0], w.debits
    for _ in range(30):
        w.tick()
    assert w.debits == [60.0, 60.0]
    assert w.rows == [] and w.calls == ["start"]


def test_operator_stop_bills_the_remainder_and_stays_down():
    w = World()
    w.tick()
    for _ in range(10):
        w.tick()
    w.tick(STOPPED)
    assert w.calls == ["start", "stop"] and not w.running
    assert w.debits == [20.0], w.debits       # first seen at t+2, stopped 20 s later
    assert w.rows == [("service_stopped", {"machine": "svc", "reason": "stopped_by_operator"})]
    assert w.state.billed_to("svc") is None
    for _ in range(5):
        w.tick(STOPPED)
    assert w.calls == ["start", "stop"] and w.debits == [20.0]
    assert w.said.count("svc: service not running: stopped_by_operator") == 1   # said once, not every tick
    w.tick()                                  # the operator starts it again
    assert w.calls == ["start", "stop", "start"]


def test_empty_wallet_suspends_and_a_top_up_restarts():
    w = World(balance=10_000)                 # a little over one minute at 0.5 credits an hour
    w.tick()
    for _ in range(70):
        w.tick()
    assert not w.running and w.calls == ["start", "stop"]
    assert w.bal <= 0
    assert [r[0] for r in w.rows] == ["machine_suspended"]
    assert w.rows[0][1]["balance_minor"] == w.bal
    n = len(w.debits)
    for _ in range(40):
        w.tick()
    assert w.calls == ["start", "stop"] and len(w.debits) == n   # down, and not charged while down
    w.bal = 500_000                           # a signed top-up lands
    w.tick()
    assert w.calls == ["start", "stop", "start"] and w.running


def test_no_wallet_no_start():
    w = World(balance=0)
    for _ in range(5):
        w.tick()
    assert w.calls == [] and w.debits == []
    assert w.said == ["svc: service not running: insufficient_balance"]


def test_hold_reasons_keep_it_down_and_stop_it_if_up():
    w = World()
    w.hold = "firewall_not_applied"
    for _ in range(3):
        w.tick()
    assert w.calls == [] and w.said == ["svc: service not running: firewall_not_applied"]
    w.hold = None
    w.tick()
    assert w.calls == ["start"]
    w.tick()
    w.hold = "install_in_progress"
    w.tick()
    assert w.calls == ["start", "stop"]
    assert w.rows[-1] == ("service_stopped", {"machine": "svc", "reason": "install_in_progress"})


def test_a_dying_vm_is_restarted_with_backoff():
    assert [service.restart_delay(n) for n in (1, 2, 3, 4, 7, 20)] == [5, 10, 20, 40, 300, 300]
    w = World()
    w.tick()
    w.tick()                                  # seen running
    w.running = False                         # it died
    w.tick()
    assert w.calls == ["start"]               # not restarted at once
    assert w.debits == [2.0]                  # what it ran is charged
    w.tick()
    w.tick()
    assert w.calls == ["start"]               # 4 s later: still inside the 5 s backoff
    w.tick()
    assert w.calls == ["start", "start"] and w.sup.vm_restarts("svc") == 1
    w.tick()
    w.running = False                         # dies again: the wait doubles
    w.tick()
    for _ in range(4):
        w.tick()
    assert w.calls == ["start", "start"]
    w.tick()
    assert w.calls == ["start", "start", "start"]
    for _ in range(70):                       # then it holds for two minutes: the count is forgotten
        w.tick()
    assert w.sup.mem["svc"]["failures"] == 0


def test_a_start_that_raises_backs_off_too():
    w = World()
    w.start_fails = True
    w.tick()
    w.tick()
    assert w.calls == ["start"] and any("failed to start" in s for s in w.said)


def test_restart_adopts_a_running_vm_without_double_charge():
    w = World()
    w.tick()
    for _ in range(20):
        w.tick()                              # 40 s up, nothing charged yet
    assert w.debits == []
    w.state = service.BillingState(w.state.path)   # the manager restarts; the VM keeps running
    w.sup = w.supervisor()
    w.t += 30                                 # ... and is down for 30 s
    for _ in range(3):
        w.tick()
    # one charge covering the whole stretch, the manager's downtime included
    assert len(w.debits) == 1 and 70.0 <= w.debits[0] <= 78.0, w.debits
    assert w.calls == ["start"]


def test_a_vm_found_dead_at_start_is_not_charged_for_the_gap():
    w = World()
    w.state.set("svc", w.t - 86_400)          # billed to yesterday; it died while the manager was down
    w.hold = "firewall_not_applied"
    w.tick()
    assert w.debits == [] and w.state.billed_to("svc") is None


def test_adopted_vm_with_no_record_bills_from_now():
    w = World()
    w.running = True                          # running, and the billing file is gone
    w.tick()
    assert w.debits == [] and w.state.billed_to("svc") == w.t


# ---------------------------------------------------------------- firewall

def test_firewall_state_file():
    path = os.path.join(tempfile.mkdtemp(), "state")
    assert service.firewall_mode("kaxtap3", path) is None             # no file: not applied
    open(path, "w").write("kaxtap3 closed\nkaxtap5 llm\nkaxtap6 open\ngarbage\n")
    assert service.firewall_mode("kaxtap3", path) == "closed"
    assert service.firewall_mode("kaxtap5", path) == "llm"
    assert service.firewall_mode("kaxtap6", path) is None             # an unknown mode is no mode
    assert service.firewall_mode("kaxtap30", path) is None            # no prefix match
    assert service.wanted_firewall_mode(ENTRY) == "closed"
    assert service.wanted_firewall_mode({"service": {"llm": True}}) == "llm"
    assert service.wanted_firewall_mode({"service": {"llm": "yes"}}) == "closed"


# ---------------------------------------------------------------- forwarder

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _upstream(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def test_forwarder_relays_both_ways_on_loopback_only():
    async def run():
        async def echo(reader, writer):
            while True:
                data = await reader.read(100)
                if not data:
                    break
                writer.write(data.upper())
                await writer.drain()
            writer.write(b"|bye")           # sent after the client half-closed
            await writer.drain()
            writer.close()

        up, up_port = await _upstream(echo)
        logs = []
        fwd = service.Forwarder(log=logs.append)
        host_port = _free_port()
        assert await fwd.ensure("svc", host_port, "127.0.0.1", up_port)
        assert fwd.listening("svc")
        assert fwd._servers["svc"][0].sockets[0].getsockname()[0] == "127.0.0.1"
        assert await fwd.ensure("svc", host_port, "127.0.0.1", up_port)   # same target: nothing to do
        assert len(logs) == 1 and str(host_port) in logs[0] and "127.0.0.1" in logs[0]

        r, w = await asyncio.open_connection("127.0.0.1", host_port)
        w.write(b"hello ")
        await w.drain()
        assert await r.readexactly(6) == b"HELLO "
        w.write(b"plant")
        w.write_eof()
        assert await asyncio.wait_for(r.read(), 5) == b"PLANT|bye"
        w.close()

        # a connection still open when the machine goes down is ended, not left to hang
        r2, w2 = await asyncio.open_connection("127.0.0.1", host_port)
        w2.write(b"x")
        assert await r2.readexactly(1) == b"X"
        await fwd.close("svc")
        assert not fwd.listening("svc")
        try:
            assert await asyncio.wait_for(r2.read(), 5) == b""
        except ConnectionError:
            pass
        w2.close()
        assert fwd._open["svc"] == set() or await asyncio.sleep(0.2) or fwd._open["svc"] == set()
        try:
            await asyncio.open_connection("127.0.0.1", host_port)
            assert False, "the port must refuse once the machine is down"
        except OSError:
            pass
        up.close()
        await up.wait_closed()

    asyncio.run(run())


def test_forwarder_closes_the_client_when_the_guest_is_not_listening():
    async def run():
        fwd = service.Forwarder(log=lambda m: None)
        host_port = _free_port()
        assert await fwd.ensure("svc", host_port, "127.0.0.1", _free_port())
        r, w = await asyncio.open_connection("127.0.0.1", host_port)
        assert await asyncio.wait_for(r.read(), 10) == b""
        w.close()
        await fwd.prune(set())
        assert not fwd.listening("svc")

    asyncio.run(run())


def test_forwarder_says_once_when_the_host_port_is_taken():
    async def run():
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        logs = []
        fwd = service.Forwarder(log=logs.append)
        for _ in range(3):
            assert not await fwd.ensure("svc", busy.getsockname()[1], "127.0.0.1", 1)
        assert len(logs) == 1 and "cannot listen" in logs[0]
        busy.close()

    asyncio.run(run())


def test_health_probe():
    async def run():
        async def http(status):
            async def handler(reader, writer):
                await reader.readline()
                writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: 0\r\n\r\n".encode())
                await writer.drain()
                writer.close()
            return await _upstream(handler)

        async def silent(reader, writer):
            await asyncio.sleep(5)
            writer.close()

        ok_srv, ok_port = await http(200)
        bad_srv, bad_port = await http(503)
        hang_srv, hang_port = await _upstream(silent)
        h = await service.http_health("127.0.0.1", ok_port, "/api/health")
        assert h["ok"] is True and isinstance(h["ms"], int)
        assert (await service.http_health("127.0.0.1", bad_port, "/"))["ok"] is False
        assert (await service.http_health("127.0.0.1", _free_port(), "/"))["ok"] is False
        h = await service.http_health("127.0.0.1", hang_port, "/", timeout=0.3)
        assert h["ok"] is False and h["ms"] < 2000
        for s in (ok_srv, bad_srv, hang_srv):
            s.close()

    asyncio.run(run())


# ---------------------------------------------------------------- status

def test_public_status_has_no_address_and_no_host_port():
    svc = {"name": "plant7-scada", "cmd": ["node"], "port": 5000, "host_port": 18003,
           "image": "node22", "health": "/api/health", "llm": False}
    guest = {"ok": "service_status",
             "status": {"name": "plant7-scada", "state": "running", "pid": 71, "since": 1795900000.5,
                        "restarts": 2, "last_exit": 1, "last_exit_at": 1795899990.0}}
    got = service.public_status(svc, guest, {"ok": True, "ms": 4}, vm_restarts=1)
    assert got == {"name": "plant7-scada", "port": 5000, "up": True, "since": 1795900000.5,
                   "restarts": 3, "health": {"ok": True, "ms": 4}}
    text = json.dumps(got)
    assert "18003" not in text and "172.19" not in text and "127.0.0.1" not in text and "pid" not in text
    down = service.public_status(svc, None, None)
    assert down == {"name": "plant7-scada", "port": 5000, "up": False, "since": None,
                    "restarts": 0, "health": None}
    backoff = service.public_status(svc, {"status": {"state": "backoff", "since": None, "restarts": 4}}, None)
    assert backoff["up"] is False and backoff["restarts"] == 4
    assert service.public_status(svc, {"error": "bad_role"}, None)["up"] is False   # an old guest agent


def test_a_service_machine_on_another_host_is_owned_but_is_nobodys_peer():
    import fleet
    f = fleet.Fleet("debain2", now=lambda: 1_000_000.0)
    snap = {"host": "skywave", "machines": {
        "fc-01": {"running": False, "balance_minor": 5, "jobs_served": 3, "brain": "agent-brain", "desk": None},
        "plant7-scada": {"running": True, "balance_minor": 9, "jobs_served": 0, "brain": None, "desk": None,
                         "kind": "service",
                         "service": {"name": "plant7-scada", "port": 5000, "up": True, "since": 1.0,
                                     "restarts": 0, "health": {"ok": True, "ms": 3}}}}}
    assert f.learn_snapshot(snap) == 2                 # the two new keys do not disturb what a reader learns
    assert f.owner_of("plant7-scada") == "skywave"     # a job for it is skywave's to refuse, not a ghost here
    assert f.peers() == [{"id": "fc-01", "host": "skywave", "brain": "agent-brain"}]
    del snap["machines"]["plant7-scada"]["kind"]       # recreated as an ordinary machine: a peer again
    f.learn_snapshot(snap)
    assert [p["id"] for p in f.peers()] == ["fc-01", "plant7-scada"]


def test_health_and_a_page_through_the_forwarder_to_the_static_server():
    # The whole inbound path with the guest replaced by a local process: the
    # static server a service machine runs, the forwarder in front of it, the
    # health probe and a plain GET through both.
    import threading
    import urllib.request
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine", "services"))
    import static_server
    root = os.path.realpath(tempfile.mkdtemp())
    open(os.path.join(root, "index.html"), "w").write("<h1>ESCO</h1>")
    guest = static_server.make_server(root, "/esco/", "127.0.0.1", 0)
    threading.Thread(target=guest.serve_forever, daemon=True).start()

    async def run():
        fwd = service.Forwarder(log=lambda m: None)
        host_port = _free_port()
        assert await fwd.ensure("plant7-esco", host_port, "127.0.0.1", guest.server_address[1])
        assert (await service.http_health("127.0.0.1", host_port, "/esco/"))["ok"] is True
        assert (await service.http_health("127.0.0.1", host_port, "/esco/missing"))["ok"] is False
        body = await asyncio.to_thread(
            lambda: urllib.request.urlopen(f"http://127.0.0.1:{host_port}/esco/", timeout=5).read())
        assert body == b"<h1>ESCO</h1>"
        await fwd.close("plant7-esco")

    try:
        asyncio.run(run())
    finally:
        guest.shutdown()
        guest.server_close()
