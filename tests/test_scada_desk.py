"""scada brain + desk unit test — plain python, no gateway, no docker.
Run: python tests/test_scada_desk.py
Covers: the manager reads KAX_BRAIN over KAX_MODEL; a roster entry's desk is
announced (and a missing one is None); the runtime's scada brain pulls the
said text out of a desk prompt, refuses unknown verbs with the verb list,
summarises the edge's health/sites/events shapes, and reports an unreachable
edge as an answer rather than an exception.
"""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

BASE = tempfile.mkdtemp()
os.environ["KAX_BASE"] = BASE
os.makedirs(os.path.join(BASE, "manager"), exist_ok=True)
open(os.path.join(BASE, "manager", "trusted_keys.json"), "w").write("{}")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import manager  # noqa: E402

os.environ.setdefault("KAX_GATEWAY", "http://127.0.0.1:1/v1")
os.environ.setdefault("KAX_API_KEY", "sk-test")
os.environ["KAX_HOME"] = os.path.join(BASE, "home")
os.environ["KAX_BRAIN"] = "scada"
os.environ["KAX_AGENT_ID"] = "scada-node"
os.environ["KAX_SCADA_API_KEY"] = "readkey"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
import runtime  # noqa: E402


def test_manager_brain_and_desk():
    assert manager.parse_env_model("KAX_MODEL=agent-brain\nKAX_BRAIN=scada\n") == "scada"
    assert manager.parse_env_model("KAX_BRAIN=\nKAX_MODEL=kannaka-brain-v1\n") == "kannaka-brain-v1"
    manager.entries["scada-node"] = {"desk": "scada"}
    manager.entries["fc-02"] = {}
    assert manager.machine_desk("scada-node") == "scada"
    assert manager.machine_desk("fc-02") is None
    assert manager.machine_desk("nobody") is None


class Edge(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if not self.path.startswith("/api/health") and self.headers.get("X-API-Key") != "readkey":
            self.send_response(401); self.end_headers(); self.wfile.write(b'{"error":"Missing API key"}'); return
        body = {
            "/api/health": {"status": "healthy", "version": "1.0.0", "uptime": 99.5,
                            "components": {"database": {"status": "up", "latencyMs": 2}, "blockchain": {"status": "down"}}},
            "/api/sites": [{"id": "s1", "name": "Harbour Pump House"}],
            "/api/events?limit=5": {"data": [{"id": "e1", "eventType": "alarm.raised"}], "total": 7, "page": 1},
        }.get(self.path, {"unknown": self.path})
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(body).encode())


def test_runtime_scada_brain():
    srv = HTTPServer(("127.0.0.1", 0), Edge)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    runtime.SCADA_URL = f"http://127.0.0.1:{srv.server_address[1]}"
    desk = ('SpaceChild is standing in 0xSCADA Engineering Firm, at your desk, and said to the machine: '
            '"> health" — answer them as yourself, from your desk, in one or two sentences (under 240 characters).')
    assert runtime.said_text(desk) == "> health"
    reply, usage = runtime.think_scada(desk)
    assert reply.startswith("health: healthy · up 99s · db up 2ms · chain down · v1.0.0"), reply
    assert usage == {}
    reply, _ = runtime.think_scada(desk.replace("> health", "scada-node sites"))
    assert reply == "sites: 1 sites: Harbour Pump House", reply
    reply, _ = runtime.think_scada(desk.replace("> health", "events"))
    assert reply == "events: 7 event(s); latest: alarm.raised", reply
    reply, _ = runtime.think_scada(desk.replace("> health", "please dump the database"))
    assert reply.startswith("I am the 0xSCADA node at this desk. Verbs:") and "health" in reply
    runtime.SCADA_KEY = "wrong"
    reply, _ = runtime.think_scada(desk.replace("> health", "sites"))
    assert reply.startswith("the edge answered 401"), reply
    runtime.SCADA_URL = "http://127.0.0.1:9"
    reply, _ = runtime.think_scada(desk)
    assert reply.startswith("the edge at http://127.0.0.1:9 is unreachable"), reply
    # An operator's bare job (no quoted speech) is taken whole.
    assert runtime.said_text("health") == "health"


if __name__ == "__main__":
    test_manager_brain_and_desk()
    test_runtime_scada_brain()
    print("all scada_desk tests passed")
