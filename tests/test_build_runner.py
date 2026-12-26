"""The build runner's job checks and machine shapes (runner/runner.py)."""
import base64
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
    (tmp_path / "bloodshot.sqfs").write_bytes(b"x")
    monkeypatch.setenv("KAX_RUNNER_FILM_DISK", str(tmp_path / "bloodshot.sqfs"))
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


FILM = "/// A film.\nnamespace bloodshot.my_film\n"


def film_job(path="film.blood", content=FILM, *more):
    return {"command": "make", "files": [{"path": path, "content": content}, *({"path": p, "content": ""} for p in more)]}


def test_a_blood_file_in_bloodshots_namespace_is_a_film(runner):
    assert runner.check_job(film_job())["film"]


def test_other_blood_projects_and_mentions_are_not_films(runner):
    assert not runner.check_job(film_job(content="namespace mission\n// not namespace bloodshot.x\n"))["film"]
    assert not runner.check_job(film_job(path="notes/film.blood"))["film"]
    assert not runner.check_job(film_job(path="film.txt"))["film"]
    assert not runner.check_job(film_job("film.blood", FILM, "MODULE.bazel"))["film"]
    os.remove(runner.FILM_DISK)
    assert not runner.check_job(film_job())["film"]


def test_a_film_machine_is_larger_and_has_no_network(runner):
    film = runner.machine_config(film=True)
    assert film["machine-config"]["vcpu_count"] == runner.FILM_VCPUS
    assert film["machine-config"]["mem_size_mib"] == runner.FILM_MEM_MIB
    assert [(d["drive_id"], d["is_read_only"]) for d in film["drives"]] == [("root", True), ("work", False)]
    assert "network-interfaces" not in film


def block(runner, name, data, size=None):
    return f"\n{runner.MARK}-FILE {name} {len(data) if size is None else size}\n{base64.b64encode(data).decode()}\n{runner.MARK}-FILEEND\n"


def test_finished_files_come_back_with_their_kind(runner):
    text = f"{runner.MARK}-BEGIN\nhi\n{runner.MARK}-EXIT 0 done\n" + block(runner, "film.mp4", b"\0film") + block(runner, "still.PNG", b"pic")
    got = runner.read_results(text)
    assert [(f["name"], f["type"], f["size"]) for f in got] == [("film.mp4", "video/mp4", 5), ("still.PNG", "image/png", 3)]
    assert base64.b64decode(got[0]["content"]) == b"\0film"
    assert runner.read_console(text) == ("hi", 0, "done")


def test_what_the_guest_says_about_its_files_is_checked(runner):
    end = f"{runner.MARK}-BEGIN\n{runner.MARK}-EXIT 0 done\n"
    for name, data, size in (("page.html", b"x", None), ("../film.mp4", b"x", None), (".film.mp4", b"x", None),
                             ("film.mp4", b"x", 2), ("film.mp4", b"", None), ("film.mp4", b"x", 99999999)):
        assert runner.read_results(end + block(runner, name, data, size)) == [], name
    assert len(runner.read_results(end + block(runner, "a.png", b"1") + block(runner, "a.png", b"2"))) == 1
    assert len(runner.read_results(end + "".join(block(runner, f"{i}.png", b"1") for i in range(20)))) == runner.MAX_RESULT_FILES
    runner.MAX_RESULT_BYTES = 5
    assert [f["name"] for f in runner.read_results(end + block(runner, "a.png", b"123") + block(runner, "b.png", b"456") + block(runner, "c.png", b"78"))] == ["a.png", "c.png"]


def test_files_before_the_exit_do_not_count(runner):
    assert runner.read_results(f"{runner.MARK}-BEGIN\n" + block(runner, "a.png", b"1") + f"{runner.MARK}-EXIT 0 done\n") == []
    assert runner.read_results(block(runner, "a.png", b"1")) == []
