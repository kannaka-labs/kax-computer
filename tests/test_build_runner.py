"""The build runner's job checks and machine shapes (runner/runner.py)."""
import importlib.util
import os
import pathlib

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent / "runner" / "runner.py"


@pytest.fixture()
def runner(tmp_path, monkeypatch):
    disk = tmp_path / "rattle.sqfs"
    disk.write_bytes(b"x")
    monkeypatch.setenv("KAX_RUNNER_RATTLE_DISK", str(disk))
    spec = importlib.util.spec_from_file_location("kax_runner", HERE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def job(*paths):
    return {"command": "make", "files": [{"path": p, "content": ""} for p in paths]}


def test_a_bazel_module_anywhere_is_a_rattle_job(runner):
    assert runner.check_job(job("MODULE.bazel", "src/lib.rt"))["rattle"]
    assert runner.check_job(job("Makefile", "brain/BUILD.bazel"))["rattle"]


def test_other_projects_are_not(runner):
    assert not runner.check_job(job("Cargo.toml", "src/main.rs"))["rattle"]
    assert not runner.check_job(job("notes/MODULE.bazel.txt"))["rattle"]


def test_no_rattle_disk_means_no_rattle_job(runner):
    os.remove(runner.RATTLE_DISK)
    assert not runner.check_job(job("MODULE.bazel"))["rattle"]


def test_a_rattle_machine_has_the_disk_read_only_and_more_memory(runner):
    plain, rattle = runner.machine_config(False), runner.machine_config(True)
    assert [d["drive_id"] for d in plain["drives"]] == ["root", "work"]
    extra = rattle["drives"][2]
    assert extra["drive_id"] == "rattle" and extra["is_read_only"] and not extra["is_root_device"]
    assert rattle["machine-config"]["mem_size_mib"] == runner.RATTLE_MEM_MIB > plain["machine-config"]["mem_size_mib"]
    assert "network-interfaces" not in rattle
