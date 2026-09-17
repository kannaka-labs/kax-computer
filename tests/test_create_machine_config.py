"""A new machine's kannaka config lands where kannaka reads it and names the
encoder — plain python. Run: python tests/test_create_machine_config.py
Before 2026-09-17 the config was written under home/.kannaka while the data
dir is home/memory, so it was never read and every machine ran on the hash
encoder default (LongMemEval hit@5 0.53 vs 0.93 with all-minilm).
"""
import os
import sys
import tempfile

os.environ["KAX_BASE"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import create_machine  # noqa: E402


def test_config_names_the_encoder():
    cfg = create_machine.kannaka_config("loom-01")
    assert 'id = "loom-01"' in cfg
    assert "[encoder]" in cfg and 'kind = "ollama"' in cfg
    assert 'base_url = "http://172.19.0.251:11434"' in cfg
    assert 'model = "all-minilm"' in cfg and "dim = 384" in cfg
    assert "enabled = false" in cfg  # swarm stays off for tenants


def test_config_is_written_to_the_data_dir():
    src = open(create_machine.__file__, encoding="utf-8").read()
    assert 'os.path.join(home, "memory", "config.toml")' in src
    assert 'os.path.join(home, ".kannaka", "config.toml")' not in src


if __name__ == "__main__":
    test_config_names_the_encoder()
    test_config_is_written_to_the_data_dir()
    print("ok test_create_machine_config")
