"""fc_backend unit test — plain python, no framework, no firecracker.

Run: python tests/test_fc_backend.py
Covers: slot arithmetic (ip/cid/mac/tap), free_slot skipping held slots and
ignoring container entries, the firecracker config shape, and the host side
of the vsock mailbox protocol driven against an in-process fake guest agent
over a socketpair: a job file is moved to processed/ ONLY after the guest
acks it (a job the guest never acks stays in inbox/), results land in the
host outbox atomically and are acked by name, pings are answered, and a
path-traversing result name is confined to the outbox and a non-.json
name is dropped.
"""
import json
import os
import socket
import sys
import tempfile
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
os.environ["KAX_BASE"] = tempfile.mkdtemp()
import fc_backend  # noqa: E402


def test_slots():
    assert fc_backend.slot_ip(0) == "172.19.100.1"
    assert fc_backend.slot_ip(15) == "172.19.100.16"
    assert fc_backend.slot_cid(0) == 3 and fc_backend.slot_cid(7) == 10
    assert fc_backend.slot_mac(15) == "AA:FC:00:00:00:0F"
    assert fc_backend.slot_tap(3) == "kaxtap3"
    roster = {"agent001": {}, "vm-a": {"runtime": "firecracker", "slot": 0},
              "vm-c": {"runtime": "firecracker", "slot": 2}, "weird": None}
    assert fc_backend.free_slot(roster) == 1
    roster["vm-b"] = {"runtime": "firecracker", "slot": 1}
    assert fc_backend.free_slot(roster) == 3
    assert fc_backend.free_slot({}) == 0
    full = {f"m{i}": {"runtime": "firecracker", "slot": i} for i in range(fc_backend.SLOTS)}
    try:
        fc_backend.free_slot(full)
        assert False, "expected no free slot"
    except RuntimeError:
        pass
    assert fc_backend.is_firecracker({"runtime": "firecracker", "slot": 1})
    assert not fc_backend.is_firecracker({}) and not fc_backend.is_firecracker(None)


def test_config():
    path = fc_backend.write_config("vm-x", 5, vcpus=2, mem_mib=768)
    cfg = json.load(open(path))
    assert cfg["machine-config"] == {"vcpu_count": 2, "mem_size_mib": 768}
    assert cfg["network-interfaces"][0]["host_dev_name"] == "kaxtap5"
    assert cfg["vsock"]["guest_cid"] == 8
    assert "ip=172.19.100.6::" in cfg["boot-source"]["boot_args"]
    assert ":vm-x:eth0:off" in cfg["boot-source"]["boot_args"]
    root, home = cfg["drives"]
    assert root["is_root_device"] and root["is_read_only"]
    assert not home["is_read_only"] and home["path_on_host"].replace("\\", "/").endswith("/vm-x/fc/home.ext4")


def _pair():
    a, b = socket.socketpair()
    return a, a.makefile("rb"), b, b.makefile("rb")


def _hangup(sock, reader):
    # makefile() holds a reference: close the reader too, and shut down the
    # socket so the peer sees EOF immediately (Windows socketpair is TCP)
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    reader.close()
    sock.close()


def test_push_jobs_acks_gate_processed():
    home = tempfile.mkdtemp()
    inbox, processed = os.path.join(home, "inbox"), os.path.join(home, "inbox", "processed")
    os.makedirs(inbox)
    json.dump({"id": "j1", "prompt": "a"}, open(os.path.join(inbox, "j1.json"), "w"))
    json.dump({"id": "j2", "prompt": "b"}, open(os.path.join(inbox, "j2.json"), "w"))
    open(os.path.join(inbox, ".j3.json.tmp"), "w").write("{")  # half-written, not a job
    host, hr, guest, gr = _pair()
    got = []

    def fake_guest():
        # ack j1, refuse j2, then hang up
        for _ in range(2):
            frame = fc_backend.read_frame(gr)
            got.append(frame)
            if frame["name"] == "j1.json":
                fc_backend.send_frame(guest, {"ok": "j1.json"})
            else:
                fc_backend.send_frame(guest, {"error": "bad_name", "name": frame["name"]})
        _hangup(guest, gr)

    t = threading.Thread(target=fake_guest)
    t.start()
    stop = threading.Event()
    try:
        fc_backend.push_jobs(host, hr, inbox, processed, stop)  # returns when the guest hangs up
    except OSError:
        pass
    t.join(5)
    assert [f["name"] for f in got] == ["j1.json", "j2.json"], got
    assert got[0]["body"] == {"id": "j1", "prompt": "a"}
    assert os.path.exists(os.path.join(processed, "j1.json")), "acked job moves to processed/"
    assert os.path.exists(os.path.join(inbox, "j2.json")), "un-acked job stays in inbox/"
    assert os.path.exists(os.path.join(inbox, ".j3.json.tmp")), "tmp files are never touched"


def test_pull_results():
    home = tempfile.mkdtemp()
    outbox = os.path.join(home, "outbox")
    os.makedirs(outbox)
    host, hr, guest, gr = _pair()
    acks = []

    def fake_guest():
        fc_backend.send_frame(guest, {"ping": 1})
        acks.append(fc_backend.read_frame(gr))
        fc_backend.send_frame(guest, {"name": "../evil.json", "body": {"x": 1}})
        fc_backend.send_frame(guest, {"name": "notjson.txt", "body": {"x": 1}})
        acks.append(fc_backend.read_frame(gr))  # traversal name is basename'd, then acked
        fc_backend.send_frame(guest, {"name": "r1.json", "body": {"id": "r1", "reply": "hi"}})
        acks.append(fc_backend.read_frame(gr))
        _hangup(guest, gr)

    t = threading.Thread(target=fake_guest)
    t.start()
    stop = threading.Event()
    fc_backend.pull_results(host, hr, outbox, stop)
    t.join(5)
    assert acks == [{"ok": "ping"}, {"ok": "evil.json"}, {"ok": "r1.json"}], acks
    assert json.load(open(os.path.join(outbox, "r1.json"))) == {"id": "r1", "reply": "hi"}
    # "../evil.json" cannot escape the outbox (basename), notjson.txt is dropped, no tmp left behind
    assert sorted(os.listdir(outbox)) == ["evil.json", "r1.json"], os.listdir(outbox)
    assert os.listdir(home) == ["outbox"], os.listdir(home)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("all fc_backend tests passed")
