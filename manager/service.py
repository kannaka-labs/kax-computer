"""Service machines: a microVM whose job is one long-lived network service.

An ordinary machine wakes for a signed message, answers, and hibernates. A
service machine has no runtime and no inbox: its guest init starts one
command (the roster entry's `service.cmd`), keeps it running, and never
powers off on idle. This module is the host half:

  roster     service_block() validates what create_machine.py records
  lifecycle  Supervisor keeps the VM running unless an operator stopped it,
             its wallet is empty, an install holds its disk, or the firewall
             that isolates its tap has not been applied
  billing    runtime_due() charges runtime every BILL_PERIOD_S while it runs,
             as the same `debit / reason: runtime` row a hibernate writes
  reach      Forwarder listens on 127.0.0.1:<host_port> and relays TCP to the
             guest; nothing listens beyond loopback and the guest can open
             no connection of its own
  status     public_status() is what the fleet snapshot says about it

Everything here takes its effects as arguments, so the tests drive it with
fakes: no firecracker, no KVM, no bus. See docs/SERVICE-MACHINES.md.
"""
import asyncio
import json
import os
import re
import shlex
import socket
import time

BILL_PERIOD_S = 60
HOST_PORT_BASE = int(os.environ.get("KAX_SERVICE_HOST_PORT_BASE", "18000"))
# Written by kax-fc-net (root) after it has applied the rules that isolate
# each service machine's tap; one "<tap> closed|llm" line per tap.
FIREWALL_STATE = os.environ.get("KAX_FC_NET_STATE", "/run/kax-fc-net.state")
HEALTH_TIMEOUT_S = 2.0
CONNECT_TIMEOUT_S = 5.0
MAX_CONNECTIONS = 512        # per service; the manager's file descriptors are shared
VM_STABLE_S = 120            # a VM up this long has its restart backoff forgotten
VM_BACKOFF_MAX_S = 300
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def is_service(entry):
    return isinstance(entry, dict) and isinstance(entry.get("service"), dict)


def parse_cmd(cmd):
    """The service command as an argv list. Accepts a JSON array of strings
    or a shell-style string; a string is split, never run through a shell."""
    if isinstance(cmd, str):
        text = cmd.strip()
        cmd = json.loads(text) if text.startswith("[") else shlex.split(text)
    if (not isinstance(cmd, list) or not cmd
            or not all(isinstance(a, str) and a and "\n" not in a and "\0" not in a for a in cmd)):
        raise ValueError("service command must be a non-empty list of non-empty strings")
    return cmd


def parse_env(text):
    """KEY=VALUE lines for the service's environment. KAX_SERVICE_* names are
    the guest init's own and may not be set from here."""
    env = {}
    for n, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        k, sep, v = line.partition("=")
        k = k.strip()
        if not sep or not ENV_KEY_RE.fullmatch(k):
            raise ValueError(f"service env line {n}: expected KEY=VALUE")
        if k.startswith("KAX_SERVICE_"):
            raise ValueError(f"service env line {n}: {k} is reserved for the guest init")
        env[k] = v.strip()
    return env


def _port(value, what):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError(f"{what} must be a port number (1-65535)")
    return value


def host_ports(roster):
    return {e["service"].get("host_port") for e in roster.values() if is_service(e)}


def free_host_port(roster, slot):
    """HOST_PORT_BASE + slot when free (the slot is unique, so it normally
    is), else the next port up that no service machine holds."""
    used = host_ports(roster)
    port = HOST_PORT_BASE + slot
    while port in used:
        port += 1
    return port


def service_block(name, cmd, port, host_port, image=None, health=None, llm=False):
    """The validated `service` block of a roster entry."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError(f"invalid service name: {name!r}")
    if image is not None and (not isinstance(image, str) or not NAME_RE.fullmatch(image)):
        raise ValueError(f"invalid service image name: {image!r}")
    if health is not None:
        if (not isinstance(health, str) or not health.startswith("/")
                or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in health)):
            raise ValueError("service health must be a URL path that starts with /")
    return {"name": name, "cmd": parse_cmd(cmd), "port": _port(port, "service port"),
            "host_port": _port(host_port, "host port"), "image": image,
            "health": health, "llm": bool(llm)}


def create_refusal(env):
    """Why a machine_create envelope may not make a service machine, or None.
    A service machine holds a host port and a firewall rule that only root on
    the host can apply, so it is created by the host operator and never from
    the bus."""
    if "service" in env:
        return "service_create_is_operator_only"
    return None


# ---------------------------------------------------------------- billing

def runtime_due(billed_to, now, period=BILL_PERIOD_S, final=False):
    """(seconds to charge now, the new billed-to time).

    `billed_to` is the instant up to which this machine's runtime has already
    been charged. Nothing is due until a full period has passed, unless
    `final` (the machine is stopping and the remainder is charged). Whole
    tenths of a second are charged and the billed-to time advances by exactly
    what was charged, so no second is charged twice and none is lost to
    rounding. A missing billed-to time, or one in the future (the clock
    stepped back), charges nothing and starts again from now."""
    if billed_to is None or now < billed_to:
        return 0.0, now
    elapsed = now - billed_to
    if elapsed < period and not final:
        return 0.0, billed_to
    secs = int(elapsed * 10) / 10
    return secs, billed_to + secs


class BillingState:
    """The billed-to time per running service machine, on disk. It is saved
    BEFORE the debit it covers, so a manager that dies between the two loses
    one charge and can never repeat one."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                d = json.load(f)
            self.d = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            self.d = {}

    def billed_to(self, mid):
        v = self.d.get(mid)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def set(self, mid, ts):
        if self.d.get(mid) == ts:
            return
        if ts is None:
            self.d.pop(mid, None)
        else:
            self.d[mid] = ts
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.d, f, indent=1)
        os.replace(tmp, self.path)


# ---------------------------------------------------------------- firewall

def firewall_mode(tap, path=None):
    """What kax-fc-net says it applied for this tap: "closed", "llm", or None
    when the tap is not listed (the rules are not in place)."""
    try:
        with open(path or FIREWALL_STATE) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0] == tap and parts[1] in ("closed", "llm"):
                    return parts[1]
    except OSError:
        pass
    return None


def wanted_firewall_mode(entry):
    return "llm" if entry["service"].get("llm") is True else "closed"


# ---------------------------------------------------------------- lifecycle

def restart_delay(failures):
    """Seconds to wait before starting a VM that has died `failures` times in
    a row: 5, 10, 20, ... capped at VM_BACKOFF_MAX_S."""
    return min(VM_BACKOFF_MAX_S, 5 * 2 ** max(0, failures - 1))


class Supervisor:
    """Keeps each service machine's VM in the state it should be in.

    tick() is called for every service machine on every manager loop pass
    with whether its VM is running. Effects come in as callables:
      start(mid)             boot the VM
      stop(mid)              awaitable; shut the VM down cleanly
      balance(mid)           wallet balance in minor units
      debit(mid, secs)       charge `secs` of runtime to the wallet
      ledger(event, machine=..., **kw)
      hold(mid, entry)       a reason the machine must not run, or None
    """

    def __init__(self, state, *, start, stop, balance, debit, ledger, hold,
                 log=print, now=time.time):
        self.state = state
        self._start, self._stop = start, stop
        self._balance, self._debit = balance, debit
        self._ledger, self._hold = ledger, hold
        self.log, self.now = log, now
        self.mem = {}

    def _m(self, mid):
        return self.mem.setdefault(mid, {"seen": False, "up_at": None, "failures": 0,
                                         "not_before": 0.0, "why": None, "vm_restarts": 0})

    def vm_restarts(self, mid):
        return self._m(mid)["vm_restarts"]

    def forget(self, mid):
        self.mem.pop(mid, None)
        self.state.set(mid, None)

    def _bill(self, mid, now, final=False):
        secs, billed_to = runtime_due(self.state.billed_to(mid), now, final=final)
        self.state.set(mid, billed_to)
        if secs > 0:
            self._debit(mid, secs)

    def _say(self, mid, m, why):
        if m["why"] != why:
            m["why"] = why
            self.log(f"{mid}: service not running: {why}")

    def hold_reason(self, mid, entry):
        if entry["service"].get("stopped"):
            return "stopped_by_operator"
        return self._hold(mid, entry)

    async def tick(self, mid, entry, running):
        m = self._m(mid)
        now = self.now()
        why = self.hold_reason(mid, entry)
        if running:
            if not m["seen"]:
                m["seen"], m["up_at"], m["why"] = True, now, None
            elif m["failures"] and now - m["up_at"] >= VM_STABLE_S:
                m["failures"] = 0
            self._bill(mid, now, final=why is not None)
            if why is None and self._balance(mid) <= 0:
                why = "insufficient_balance"
                self._bill(mid, now, final=True)
            if why is None:
                return
            self.state.set(mid, None)
            m["seen"], m["up_at"] = False, None
            await self._stop(mid)
            if why == "insufficient_balance":
                bal = self._balance(mid)
                self._ledger("machine_suspended", machine=mid, balance_minor=bal)
                self.log(f"{mid} SUSPENDED (balance {bal / 1_000_000:.4f})")
            else:
                self._ledger("service_stopped", machine=mid, reason=why)
            self._say(mid, m, why)
            return
        if m["seen"]:
            # It was up on the last pass and nobody asked it to stop.
            self._bill(mid, now, final=True)
            m["seen"], m["up_at"] = False, None
            m["failures"] += 1
            m["not_before"] = now + restart_delay(m["failures"])
            self.log(f"{mid}: service VM exited; restart in {restart_delay(m['failures'])}s "
                     f"(failure {m['failures']})")
        # Not running: there is nothing left to charge. A billed-to time found
        # here belongs to a VM that died while the manager was down; when it
        # died is unknown, so that tail is not charged.
        self.state.set(mid, None)
        if why is None and self._balance(mid) <= 0:
            why = "insufficient_balance"
        if why is None and now < m["not_before"]:
            why = "restart_backoff"
        if why is not None:
            self._say(mid, m, why)
            return
        m["why"] = None
        try:
            self._start(mid)
            m["vm_restarts"] += 1 if m["failures"] else 0
        except Exception as e:
            m["failures"] += 1
            m["not_before"] = now + restart_delay(m["failures"])
            self.log(f"{mid}: service VM failed to start: {e}")


# ---------------------------------------------------------------- reach

async def _copy(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (OSError, asyncio.IncompleteReadError):
        pass
    finally:
        # Half-close: the other direction may still be carrying a response.
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except (OSError, RuntimeError):
            pass


class Forwarder:
    """One loopback listener per running service machine, relaying raw TCP
    (so HTTP and WebSocket alike) to the guest's service port. Connections
    only ever start on the host side; the guest cannot use this to call out."""

    def __init__(self, log=print, bind="127.0.0.1"):
        self.log = log
        self.bind = bind
        self._servers = {}   # mid -> (server, (host_port, target_ip, target_port))
        self._open = {}      # mid -> writers of its open connections, both sides
        self._failed = {}    # mid -> the target whose bind failure was already logged

    def listening(self, mid):
        return mid in self._servers

    async def ensure(self, mid, host_port, target_ip, target_port):
        want = (host_port, target_ip, target_port)
        cur = self._servers.get(mid)
        if cur and cur[1] == want:
            return True
        if cur:
            await self.close(mid)
        try:
            server = await asyncio.start_server(
                lambda r, w: self._handle(mid, target_ip, target_port, r, w),
                self.bind, host_port)
        except OSError as e:
            if self._failed.get(mid) != want:
                self._failed[mid] = want
                self.log(f"{mid}: cannot listen on {self.bind}:{host_port}: {e}")
            return False
        self._failed.pop(mid, None)
        self._servers[mid] = (server, want)
        self.log(f"{mid}: forwarding {self.bind}:{host_port} -> guest port {target_port}")
        return True

    async def close(self, mid):
        cur = self._servers.pop(mid, None)
        self._failed.pop(mid, None)
        if cur:
            cur[0].close()
        # A connection to a guest that is gone would otherwise hang until TCP
        # gave up on it: end them with the listener.
        for w in list(self._open.get(mid, ())):
            try:
                w.close()
            except (OSError, RuntimeError):
                pass
        if cur:
            await cur[0].wait_closed()

    async def prune(self, keep):
        for mid in [m for m in self._servers if m not in keep]:
            await self.close(mid)

    async def _handle(self, mid, ip, port, reader, writer):
        up_writer = None
        mine = self._open.setdefault(mid, set())
        mine.add(writer)
        try:
            if len(mine) > 2 * MAX_CONNECTIONS:
                return
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), CONNECT_TIMEOUT_S)
            mine.add(up_writer)
            for w in (writer, up_writer):
                # So a peer that vanished without closing is noticed in the end.
                sock = w.get_extra_info("socket")
                if sock is not None:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            await asyncio.gather(_copy(reader, up_writer), _copy(up_reader, writer))
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            for w in (writer, up_writer):
                if w is not None:
                    mine.discard(w)
                    try:
                        w.close()
                    except (OSError, RuntimeError):
                        pass


async def http_health(host, port, path, timeout=HEALTH_TIMEOUT_S):
    """{"ok", "ms"} for one HTTP GET. ok means a 2xx or 3xx status line
    arrived within the timeout."""
    t0 = time.perf_counter()

    async def probe():
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
            parts = (await reader.readline()).split()
            return len(parts) >= 2 and parts[0].startswith(b"HTTP/") and parts[1][:1] in (b"2", b"3")
        finally:
            writer.close()

    try:
        ok = await asyncio.wait_for(probe(), timeout)
    except (OSError, asyncio.TimeoutError, ValueError):
        ok = False
    return {"ok": bool(ok), "ms": round((time.perf_counter() - t0) * 1000)}


# ---------------------------------------------------------------- status

def public_status(svc, guest, health, vm_restarts=0):
    """The `service` block of the fleet snapshot. No address and no host
    port: the snapshot is public and how a service is reached is not."""
    st = guest.get("status") if isinstance(guest, dict) else None
    st = st if isinstance(st, dict) else {}
    up = st.get("state") == "running"
    since = st.get("since")
    restarts = st.get("restarts")
    return {
        "name": svc.get("name"),
        "port": svc.get("port"),
        "up": up,
        "since": since if up and isinstance(since, (int, float)) else None,
        "restarts": (restarts if isinstance(restarts, int) else 0) + vm_restarts,
        "health": health,
    }
