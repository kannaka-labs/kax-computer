"""Host memory as the aggregate of its machines' memories.

The skywave arrangement, made repeatable: a host node (skywave, a future
groundwave, any box that runs the manager) has its own kannaka HRM store, and
each machine it hosts (/srv/kax/machines/<id>/home/memory) has its own.
The machines' memories are THEIRS — this class never reads memory content,
only per-store counts and consciousness level — but the HOST's memory should
reflect what it hosts: the fleet snapshot carries a host_memory block, and
material changes are rolled up into the host's own store as one-line facts
("My machine kannaka-01 now holds 12 memories"), so the host's HRM genuinely
aggregates its machines at the summary level.

Two constraints shape the implementation:

- An HRM store has ONE writer. A machine that is running may be writing its
  store, so we never spawn `kannaka status` against a running machine's dir —
  its last-known numbers are served from the cache instead, marked stale.
- `kannaka remember` is a real act on the host's mind. Rollups are throttled:
  only when a machine's count actually changes, and at most once per machine
  per REMEMBER_MIN_INTERVAL_S, so a chatty machine cannot flood the host.
"""

import json
import os
import subprocess
import time

REFRESH_MIN_INTERVAL_S = 300          # at most one store scan per 5 minutes
REMEMBER_MIN_INTERVAL_S = 6 * 3600    # at most one rollup memory per machine per 6h


class HostMemoryAggregate:
    def __init__(self, base="/srv/kax", kannaka_bin=None, cache_path=None,
                 refresh_s=REFRESH_MIN_INTERVAL_S):
        self.base = base
        # A list so tests can stub with [sys.executable, "fake_kannaka.py"].
        self.kannaka_bin = kannaka_bin or [os.path.expanduser("~/.local/bin/kannaka")]
        self.cache_path = cache_path or os.path.join(base, "manager", "host-memory-cache.json")
        self.refresh_s = refresh_s
        self._cache = self._load_cache()

    # -- store discovery -------------------------------------------------

    def machine_store(self, mid):
        # The container runs with KANNAKA_DATA_DIR=/home/kax/memory
        # (create_machine.py), which the volume maps to home/memory — NOT
        # home/.kannaka. Getting this wrong is worse than a zero count:
        # `kannaka status` against an uninitialized dir SCAFFOLDS a fresh
        # store there (config.toml/.encoder), which is why _read_store
        # refuses to probe a dir with no kannaka.hrm.
        return os.path.join(self.base, "machines", mid, "home", "memory")

    # -- cache -----------------------------------------------------------

    def _load_cache(self):
        try:
            with open(self.cache_path) as f:
                return json.load(f)
        except Exception:
            return {"as_of": 0, "machines": {}, "remembered": {}}

    def _save_cache(self):
        tmp = self.cache_path + ".tmp"
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(self._cache, f, indent=1)
        os.replace(tmp, self.cache_path)

    # -- reading one machine (only when it is not running) ---------------

    def _read_store(self, mid):
        """`kannaka status` against the machine's store. Returns
        {"memories": int, "level": str} or None on any failure."""
        store = self.machine_store(mid)
        # Probe ONLY a store that already exists: status is not read-only
        # against an empty dir — it initializes one. No .hrm, no spawn; an
        # unstarted machine honestly aggregates as zero memories.
        if not os.path.isfile(os.path.join(store, "kannaka.hrm")):
            return {"memories": 0, "level": "dormant"}
        env = dict(os.environ, KANNAKA_DATA_DIR=store)
        try:
            r = subprocess.run(self.kannaka_bin + ["status"], env=env,
                               capture_output=True, text=True, timeout=30)
            d = json.loads(r.stdout)
            return {"memories": int(d.get("active_memories", 0)),
                    "level": d.get("consciousness_level")}
        except Exception:
            return None

    # -- the aggregate ---------------------------------------------------

    def refresh(self, running_by_mid):
        """Scan every rostered machine's store (skipping running ones) and
        update the cache. `running_by_mid` is {machine_id: bool}. Returns the
        snapshot block. Rate-limited; between refreshes the cache is served."""
        now = time.time()
        if now - self._cache.get("as_of", 0) < self.refresh_s:
            return self.snapshot_block()

        for mid, running in sorted(running_by_mid.items()):
            prev = self._cache["machines"].get(mid, {})
            if running:
                # Single-writer rule: the machine owns its store right now.
                prev["stale"] = True
                self._cache["machines"][mid] = prev
                continue
            got = self._read_store(mid)
            if got is None:
                prev["stale"] = True
                self._cache["machines"][mid] = prev
                continue
            got["stale"] = False
            self._cache["machines"][mid] = got
            self._maybe_remember(mid, prev.get("memories"), got["memories"], now)

        # Drop machines that left the roster.
        for mid in list(self._cache["machines"]):
            if mid not in running_by_mid:
                del self._cache["machines"][mid]

        self._cache["as_of"] = now
        self._save_cache()
        return self.snapshot_block()

    def snapshot_block(self):
        machines = self._cache.get("machines", {})
        total = sum(m.get("memories") or 0 for m in machines.values())
        return {
            "total_memories": total,
            "machines": {mid: {k: m.get(k) for k in ("memories", "level", "stale")}
                         for mid, m in sorted(machines.items())},
            "as_of": round(self._cache.get("as_of", 0), 3),
        }

    # -- rolling material changes into the HOST's own store --------------

    def _maybe_remember(self, mid, prev_count, new_count, now):
        if prev_count == new_count:
            return
        # A first sighting of an EMPTY machine is not worth a memory — the
        # host should remember minds forming, not absences. (Rollups begin
        # once there is something to count, or a known number changes.)
        if prev_count is None and new_count == 0:
            return
        last = self._cache.setdefault("remembered", {}).get(mid, 0)
        if now - last < REMEMBER_MIN_INTERVAL_S:
            return
        text = (f"My machine {mid} now holds {new_count} memories"
                + (f" (was {prev_count})" if prev_count is not None else "")
                + ". Its memories are its own; I keep the count.")
        try:
            # No KANNAKA_DATA_DIR override: this writes to the HOST's store.
            subprocess.run(self.kannaka_bin + ["remember", text, "--importance", "0.55"],
                           capture_output=True, text=True, timeout=30)
            self._cache["remembered"][mid] = now
        except Exception:
            pass  # a missed rollup is recoverable; the next change retries
