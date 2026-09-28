"""gateway/config.yaml unit test — plain python, no gateway, no yaml dependency.
Run: python tests/test_gateway_config.py
Covers (#38): every credential and endpoint in the committed config is an
os.environ/ reference, never a literal; the open-weight route exists under a
kannaka-brain* name, which is what makes the runtime use the Kannaka prompt and
its long CPU timeout for a machine on it; and the gateway's own timeout for
that route is not shorter than the runtime's, or the gateway would cut a slow
CPU answer off first and the machine would report a timeout that never
happened on its side.
"""
import os
import re
import sys
import tempfile

os.environ.setdefault("KAX_GATEWAY", "http://127.0.0.1:1/v1")
os.environ.setdefault("KAX_API_KEY", "sk-test")
os.environ["KAX_HOME"] = os.path.join(tempfile.mkdtemp(), "home")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine"))
import runtime  # noqa: E402

CFG = open(os.path.join(os.path.dirname(__file__), "..", "gateway", "config.yaml"), encoding="utf-8").read()


def entries():
    """model_name -> {param: value} for each model_list entry."""
    out = {}
    for block in re.split(r"\n\s*-\s*model_name:\s*", "\n" + CFG.split("litellm_settings:")[0])[1:]:
        name, _, rest = block.partition("\n")
        out[name.strip()] = dict(re.findall(r"^\s+(\w+):\s*(\S+)\s*$", rest, re.M))
    return out


def test_secrets_and_endpoints_are_environment_references():
    for name, params in entries().items():
        for k in ("api_key", "api_base"):
            if k in params:
                assert params[k].startswith("os.environ/"), (name, k, params[k])
    assert CFG.count("master_key: os.environ/") == 1


def test_the_open_weight_route_is_named_so_the_runtime_treats_it_as_kannaka():
    e = entries()
    assert "agent-brain" in e, sorted(e)
    kannaka = [n for n in e if runtime.is_kannaka_brain(n)]
    assert kannaka == ["kannaka-brain-7b-v1"], sorted(e)
    assert e["kannaka-brain-7b-v1"]["model"].endswith("/kannaka-brain-7b-v1"), e["kannaka-brain-7b-v1"]


def test_gateway_timeout_is_not_shorter_than_the_runtimes():
    params = entries()["kannaka-brain-7b-v1"]
    assert "timeout" in params, params
    assert int(params["timeout"]) >= runtime.KANNAKA_TIMEOUT_S, (params["timeout"], runtime.KANNAKA_TIMEOUT_S)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("all gateway_config tests passed")
