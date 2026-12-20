"""The invocation's side of restoring and of hash-clash warnings (wiki Architecture §5, §6)."""

import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from zest.core.encoding import encode
from zest.session.planning import Phase, Planner, _blocked_message, _values_behind
from zest.state import entries, facts, manifests, restore
from zest.state.fileindex import FileIndex
from zest.state.layout import create_root
from zest.surfaces import cli

ZEST = str(Path(sys.executable).with_name("zest"))

ZESTFILE = """
from pathlib import Path
from zest import Out, needs, source

spec = source("spec.txt")

def gen(files=needs(spec), *, out: Out) -> Path:
    with open("@COUNTER@", "a") as f:
        f.write("x")
    (out / "result.txt").write_text("".join(Path(f).read_text() for f in files))
    return out / "result.txt"
"""


def zest(cwd, *args):
    return subprocess.run([ZEST, *args], cwd=cwd, capture_output=True, text=True, timeout=120, check=False)


def test_an_entry_that_disappears_during_a_restore_is_a_miss_and_the_task_runs(tmp_path, monkeypatch, capfd):
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("")
    counter = tmp_path / "counter"
    (project / "Zestfile.py").write_text(ZESTFILE.replace("@COUNTER@", str(counter)))
    for text in ("v1\n", "v2\n"):
        (project / "spec.txt").write_text(text)
        assert zest(project, "gen").returncode == 0
    (project / "spec.txt").write_text("v1\n")
    assert counter.read_text() == "xx"

    def entry_lost(entry, *args):
        raise entries.EntryGone(entry.path)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(restore, "_write", entry_lost)
    capfd.readouterr()
    assert cli.main(["-C", str(project), "gen"]) == 0
    monkeypatch.undo()
    err = capfd.readouterr().err
    assert counter.read_text() == "xxx", "the lost entry counts as a miss, so the task ran"
    assert "didn't write" not in err and "rescued" not in err
    assert zest(project, "gen").returncode == 0
    assert counter.read_text() == "xxx"
    assert not (project / ".zest" / "rescued").exists() or not any((project / ".zest" / "rescued").iterdir())


def test_the_blocked_message_names_one_file_as_it_and_several_as_them():
    one = _blocked_message("gen", ["/p/out/a.txt"], "/p")
    assert "delete it" in one and "replace or remove it" in one and "`out/a.txt`" in one
    several = _blocked_message("gen", ["/p/out/a", "/p/out/b", "/p/out/c", "/p/out/d"], "/p")
    assert "delete them" in several and "replace or remove them" in several and "and 1 more" in several


def run_of(assignment, keyed):
    return SimpleNamespace(assignment=[(n, encode(v)) for n, v in assignment], keyed=keyed)


def test_the_default_directory_depends_on_every_keyed_value_and_a_template_on_the_values_it_names():
    run = run_of([("seed", 1), ("config", "a"), ("note", "x")], ["seed", "config"])
    assert [n for n, _, _ in _values_behind(run, None)] == ["seed", "config"]
    assert [n for n, _, _ in _values_behind(run, ".build/sim/seed_{seed}/")] == ["seed"]
    assert [n for n, _, _ in _values_behind(run, ".build/sim/seed_{seed}/{hash}/")] == ["seed", "config"]


NAME = "tid/" + "ab" * 32


def test_the_planner_judges_a_location_by_its_manifest_when_planning_and_by_every_file_when_executing(tmp_path):
    layout = create_root(str(tmp_path / "project"))
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.txt").write_text("A")
    (tmp_path / "src").write_bytes(b"A")
    files = (
        entries.OutFile("", entries.FileKind.DIR, 0o755),
        entries.OutFile("a.txt", entries.FileKind.FILE, 0o644, 1, b"d" * 32, None, str(tmp_path / "src")),
    )
    new = entries.NewEntry(
        "t", "tid", "ab" * 32, (), b"r" * 32, 1.0, 100.0, None, (), b"v", (), {}, [entries.OutLocation(str(out), files)]
    )
    entries.store(layout, new)
    manifests.finish(layout, str(out), "r", "z:t", entry=NAME)
    (out / "extra.txt").write_text("mine")
    workspace = SimpleNamespace(layout=layout, index=FileIndex(layout))
    planner = Planner(None, None, None, None, workspace, None, None)  # ty: ignore[invalid-argument-type]
    spec = SimpleNamespace(id="tid", full_path="t")
    key = bytes.fromhex("ab" * 32)
    args = (spec, key, [str(out)], ())
    entry, planned = planner.entry_facts(*args, phase=Phase.PLAN)  # ty: ignore[invalid-argument-type]
    assert entry is not None and planned == (facts.LocationState.HOLDS,)
    _, executing = planner.entry_facts(*args)  # ty: ignore[invalid-argument-type]
    assert executing == (facts.LocationState.OTHER,)
    _, given = planner.entry_facts(*args, read={str(out): None})  # ty: ignore[invalid-argument-type]
    assert given == (facts.LocationState.OTHER,)


@pytest.mark.parametrize("operation", ["load", "save"])
def test_a_file_index_isnt_changed_by_another_thread_while_it_reads_or_merges_the_disk(tmp_path, operation):
    """`load` and `save` read the file on disk and then merge it with the records; a record made by another thread
    in between has to wait until they are done."""
    layout = create_root(str(tmp_path / "project"))
    index = FileIndex(layout)
    stat = (1, 2, 3, 4, 5)
    index.record("/f/first", stat, b"d" * 32)
    reading = threading.Event()
    release = threading.Event()
    recorded = threading.Event()
    real = index._read_disk

    def slow_read_disk():
        reading.set()
        assert release.wait(10)
        return real()

    index._read_disk = slow_read_disk
    first = threading.Thread(target=getattr(index, operation))
    first.start()
    assert reading.wait(10)

    def record_second():
        index.record("/f/second", stat, b"e" * 32)
        recorded.set()

    second = threading.Thread(target=record_second)
    second.start()
    assert not recorded.wait(0.3), "a record was made while the index was reading the disk"
    release.set()
    first.join(10)
    second.join(10)
    assert recorded.is_set()
    assert set(index._records) >= {"/f/first", "/f/second"}


LOCAL = """
from zest import Out, cached

@cached(local=["big.vcd"])
def sim(*, out: Out):
    with open("@COUNTER@", "a") as f:
        f.write("x")
    with open("@COUNTER@") as f:
        (out / "big.vcd").write_text("run %d" % len(f.read()))
"""


def local_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("")
    counter = tmp_path / "counter"
    (project / "Zestfile.py").write_text(LOCAL.replace("@COUNTER@", str(counter)))
    done = zest(project, "sim")
    assert done.returncode == 0, done.stderr
    (big,) = project.rglob("big.vcd")
    return project, counter, big


def test_a_local_miss_replaces_the_entry_so_the_next_run_is_up_to_date(tmp_path):
    project, counter, big = local_project(tmp_path)
    big.unlink()  # the rerun writes other content than the entry records
    assert zest(project, "sim").returncode == 0
    assert zest(project, "sim").returncode == 0
    assert counter.read_text() == "xx"


def test_an_up_to_date_run_checks_the_content_of_its_local_copies(tmp_path):
    project, counter, big = local_project(tmp_path)
    then = big.stat()
    big.write_text("RUN 1")
    os.utime(big, ns=(then.st_atime_ns, then.st_mtime_ns))
    assert zest(project, "sim").returncode == 0
    assert counter.read_text() == "xx"


def test_changing_what_is_local_gives_the_run_another_entry(tmp_path):
    project, counter, big = local_project(tmp_path)
    zestfile = project / "Zestfile.py"
    zestfile.write_text(zestfile.read_text().replace('@cached(local=["big.vcd"])\n', ""))
    assert zest(project, "sim").returncode == 0
    assert counter.read_text() == "xx"
    big.unlink()
    assert zest(project, "sim").returncode == 0
    assert counter.read_text() == "xx", "the outputs are stored, so they are restored"
    assert big.read_text() == "run 2"


CLASH = """
from zest import Out, always

@always
def join(a: str, b: str, *, out: Out = ".build/{a}{b}/"):
    (out / "x").write_text(a)
"""


def test_a_task_without_a_cache_key_warns_about_a_hash_clash(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "Zestfile.py").write_text(CLASH)
    assert zest(tmp_path, "join", "a=1", "b=23").returncode == 0
    second = zest(tmp_path, "join", "a=12", "b=3")
    assert second.returncode == 0, second.stderr
    assert "hash clash" in second.stderr


def test_an_entry_evicted_before_the_restore_reads_it_is_a_miss_and_the_task_runs(tmp_path, monkeypatch, capfd):
    project, counter = _restorable(tmp_path)
    read = entries.read

    def evicted(layout, task_id, key, with_data=True):
        return read(layout, task_id, key, with_data) if not with_data else None

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entries, "read", evicted)
    capfd.readouterr()
    assert cli.main(["-C", str(project), "gen"]) == 0
    monkeypatch.undo()
    assert counter.read_text() == "xxx"


def _restorable(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("")
    counter = tmp_path / "counter"
    (project / "Zestfile.py").write_text(ZESTFILE.replace("@COUNTER@", str(counter)))
    for text in ("v1\n", "v2\n"):
        (project / "spec.txt").write_text(text)
        assert zest(project, "gen").returncode == 0
    (project / "spec.txt").write_text("v1\n")
    return project, counter


def test_an_up_to_date_run_whose_local_copies_are_gone_runs_and_replaces_its_entry(tmp_path, monkeypatch, capfd):
    project, counter, _ = local_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(restore, "local_intact", lambda entry, index: False)
    capfd.readouterr()
    assert cli.main(["-C", str(project), "sim"]) == 0
    monkeypatch.undo()
    assert counter.read_text() == "xx", "the run found its local copies missing, so it ran"
    assert zest(project, "sim").returncode == 0
    assert counter.read_text() == "xx", "the run replaced the entry, so the next one is up to date"
