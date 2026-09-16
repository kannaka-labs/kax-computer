"""ratelimit unit test — plain python.  Run: python tests/test_ratelimit.py
Covers: the default lets a steady sender through and stops a loop at the
limit inside the window; a refused wake is not recorded (so refusals do not
extend the wall); the window slides; a roster override raises or lowers the
limit and a junk override is ignored; retry_after_s counts to the oldest hit.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import ratelimit  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def test_loop_hits_the_wall_and_steady_sender_does_not():
    clk = Clock()
    rl = ratelimit.RateLimiter(now=clk, window_s=600, default_max=3)
    assert rl.allow("m") and rl.allow("m") and rl.allow("m")
    assert rl.allow("m") is False, "fourth wake inside the window must be refused"
    assert rl.allow("m") is False, "and refusing again does not change anything"
    assert rl.retry_after_s("m") == 601
    # a different machine is a different bucket
    assert rl.allow("other") is True
    # the window slides: once the oldest hit ages out, one more is allowed
    clk.t += 601
    assert rl.allow("m") is True
    assert rl.allow("m") is True   # 2nd and 3rd hits also aged out? no: they were at t0 too
    assert rl.allow("m") is True
    assert rl.allow("m") is False


def test_roster_override_and_junk():
    clk = Clock()
    rl = ratelimit.RateLimiter(now=clk, window_s=600, default_max=3)
    assert rl.limit_for({"max_jobs_per_window": 1}) == 1
    assert rl.limit_for({"max_jobs_per_window": 50}) == 50
    for junk in ({"max_jobs_per_window": 0}, {"max_jobs_per_window": -1},
                 {"max_jobs_per_window": "9"}, {"max_jobs_per_window": True}, {}, None):
        assert rl.limit_for(junk) == 3, junk
    assert rl.allow("tight", {"max_jobs_per_window": 1}) is True
    assert rl.allow("tight", {"max_jobs_per_window": 1}) is False


def test_refusal_is_not_recorded():
    clk = Clock()
    rl = ratelimit.RateLimiter(now=clk, window_s=100, default_max=1)
    assert rl.allow("m") is True
    for _ in range(50):
        assert rl.allow("m") is False
    clk.t += 101
    assert rl.allow("m") is True, "fifty refusals must not have extended the wall"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all ratelimit tests passed")
