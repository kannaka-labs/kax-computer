"""FamilyGate unit test — plain python (asyncio.run), no NATS, no ollama.
Run: python tests/test_gate.py
Covers: the first job holds the only slot at once; the second waits and
starts the moment the first is released (FIFO, and a burst of releases
never wakes more waiters than slots); a hold with no reply expires after
timeout_s and frees the slot; releasing an unknown id is a no-op; `ahead`
counts what a new arrival would wait behind; limit 2 lets two run.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
from gate import FamilyGate  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_000.0

    def __call__(self):
        return self.t


async def scenario_fifo():
    clk = Clock()
    g = FamilyGate(limit=1, timeout_s=480, now=clk, log=lambda m: None)
    assert await g.acquire("j1", "fc-03") == 0.0
    assert g.in_flight() == 1 and g.busy()
    assert g.ahead() == 1

    order = []

    async def waiter(jid, mid):
        w = await g.acquire(jid, mid)
        order.append((jid, w))

    t2 = asyncio.create_task(waiter("j2", "fc-04"))
    t3 = asyncio.create_task(waiter("j3", "fc-05"))
    await asyncio.sleep(0)
    assert len(g.waiters) == 2 and g.ahead() == 3, (len(g.waiters), g.ahead())
    assert order == [], "nothing starts while j1 holds the slot"

    clk.t += 40
    assert g.release("j1") is True
    await asyncio.sleep(0)
    assert order == [("j2", 40.0)], order          # FIFO: j2 first, waited 40 s
    assert g.in_flight() == 1 and "j2" in g.holds
    assert "j3" not in g.holds, "one slot, one waiter woken"

    assert g.release("j2") is True
    await asyncio.sleep(0)
    assert [j for j, _ in order] == ["j2", "j3"]
    assert g.release("j3") is True and g.in_flight() == 0 and not g.busy()
    assert g.release("nope") is False
    await asyncio.gather(t2, t3)


async def scenario_expiry():
    clk = Clock()
    msgs = []
    g = FamilyGate(limit=1, timeout_s=480, now=clk, log=msgs.append)
    await g.acquire("dead", "fc-03")
    started = []

    async def waiter():
        started.append(await g.acquire("next", "fc-04"))

    t = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    clk.t += 479
    assert g.expire() == [] and started == []
    clk.t += 2
    assert g.expire() == ["dead"]
    await asyncio.sleep(0)
    assert started == [481.0], started
    assert "dead" not in g.holds and "next" in g.holds
    assert any("held a slot" in m for m in msgs)
    await t


async def scenario_limit_two():
    g = FamilyGate(limit=2, now=Clock(), log=lambda m: None)
    assert await g.acquire("a", "m1") == 0.0
    assert await g.acquire("b", "m2") == 0.0
    assert g.busy() and g.ahead() == 1
    g.release("a")
    assert not g.busy() and g.ahead() == 0


if __name__ == "__main__":
    asyncio.run(scenario_fifo())
    asyncio.run(scenario_expiry())
    asyncio.run(scenario_limit_two())
    print("all gate tests passed")
