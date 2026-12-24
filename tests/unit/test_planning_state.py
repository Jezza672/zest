"""History and usage records, and the content of `Path` inputs as the planner hashes them."""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from zest.core.encoding import NotEncodable, encode, unencodable
from zest.session.planning import Planner, check_encodable
from zest.state import entries, history, usage
from zest.state.fileindex import GRANULARITY_NS, FileIndex
from zest.state.layout import create_root


@pytest.fixture
def layout(tmp_path):
    return create_root(str(tmp_path / "project"))


def record(**kw: object) -> history.RunRecord:
    base: dict = dict(  # noqa: C408
        task="t",
        task_id="tid",
        assignment="asg",
        values=(("w", "8"),),
        outcome=history.Outcome.OK,
        started=1.0,
        duration=2.0,
        key="ab",
        components={"code": "cd"},
        log="inv-1",
        entry="tid/ab",
        listings=(),
        snapshots=(),
    )
    base.update(kw)
    return history.RunRecord(**base)  # type: ignore[invalid-argument-type]


def test_a_run_record_reads_back(layout):
    history.write(layout, record())
    assert history.read(layout, "tid", "asg") == record()


def test_a_newer_record_replaces_the_one_of_the_same_assignment_only(layout):
    history.write(layout, record())
    history.write(layout, record(assignment="other", key="ff"))
    history.write(layout, record(key="ee"))
    found = history.read(layout, "tid", "asg")
    assert found is not None and found.key == "ee"
    other = history.read(layout, "tid", "other")
    assert other is not None and other.key == "ff"


def test_a_missing_or_damaged_record_is_none(layout):
    assert history.read(layout, "tid", "asg") is None
    history.write(layout, record())
    with open(history.record_path(layout, "tid", "asg"), "wb") as f:
        f.write(b"{")
    assert history.read(layout, "tid", "asg") is None


def test_a_listing_is_stored_once_and_read_back(layout):
    history.store_listing(layout, "abc", b"data")
    history.store_listing(layout, "abc", b"data")
    assert history.read_listing(layout, "abc") == b"data"
    assert history.read_listing(layout, "zzz") is None


def test_a_usage_record_reads_back(layout):
    record = usage.UsageRecord(
        "inv-1",
        used=(usage.Used("tid/ab", 3.5),),
        added=(usage.Added("tid/ab", 4096, 1.5),),
        removed=(usage.Sized("tid/cd", 8192),),
        logs_added=(usage.Sized("inv-1-run", 4096),),
        logs_removed=(usage.Sized("old-log", 4096),),
        tasks=(("tid", "/p/Zestfile.py:task"),),
    )
    path = usage.write(layout, record)
    assert usage.read(path) == record


# the content of a directory input -----------------------------------------------------------------------------


def planner(layout) -> Planner:
    index = FileIndex(layout, lambda: time.time_ns() + 60 * GRANULARITY_NS)
    workspace = SimpleNamespace(layout=layout, index=index)
    return Planner(None, None, None, None, workspace, None, None)  # ty: ignore[invalid-argument-type]


def test_a_missing_path_has_no_content_and_is_watched_as_missing(layout, tmp_path):
    found = planner(layout).content(str(tmp_path / "nope"), ())
    assert found.kind == "missing"
    assert found.watch == (str(tmp_path / "nope"), None)


def test_a_directory_digest_changes_when_a_file_is_added_or_removed(layout, tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "a").write_text("a")
    first = planner(layout).content(str(d), ()).digest
    (d / "b").write_text("b")
    second = planner(layout).content(str(d), ()).digest
    assert second != first
    (d / "b").unlink()
    assert planner(layout).content(str(d), ()).digest == first


def test_a_directory_digest_covers_dot_files_and_linked_directories(layout, tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "a").write_text("a")
    first = planner(layout).content(str(d), ()).digest
    (d / ".hidden").write_text("h")
    second = planner(layout).content(str(d), ()).digest
    assert second != first
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "f").write_text("f")
    os.symlink(tmp_path / "other", d / "link")
    assert planner(layout).content(str(d), ()).digest != second


def test_a_link_loop_in_a_directory_is_hashed_without_end(layout, tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "a").write_text("a")
    os.symlink(d, d / "again")
    found = planner(layout).content(str(d), ())
    assert found.kind == "dir"
    assert [rel for rel, _ in found.files] == ["a"]


def test_the_state_directory_and_the_runs_own_writes_are_left_out(layout, tmp_path):
    root = tmp_path / "project"
    (root / "mine").mkdir()
    (root / "src.txt").write_text("s")
    base = planner(layout).content(str(root), (str(root / "mine"),)).digest
    (root / "mine" / "out.txt").write_text("o")
    (root / ".zest" / "junk").write_text("j")
    again = planner(layout).content(str(root), (str(root / "mine"),)).digest
    assert again == base
    (root / "unlisted.txt").write_text("a file below the root that isn't skipped")
    assert planner(layout).content(str(root), (str(root / "mine"),)).digest != base


# keyed values that can't be encoded ------------------------------------------------------------------------


def _run(own, keyed):
    return SimpleNamespace(own=own, keyed=keyed)


def test_a_keyed_value_that_cant_be_pickled_is_refused():
    spec = SimpleNamespace(name="build")
    with pytest.raises(NotEncodable) as caught:
        check_encodable(spec, _run((("opts", unencodable("Opaque")),), ("opts",)))  # ty: ignore[invalid-argument-type]
    message = str(caught.value)
    assert "`build`" in message and "`opts`" in message and "Opaque" in message
    assert "@parameter" in message and "Unkeyed" in message and "pickled" in message


def test_an_unkeyed_encodable_or_pickled_value_is_accepted():
    spec = SimpleNamespace(name="build")
    check_encodable(spec, _run((("opts", unencodable("Opaque", b"digest")),), ("opts",)))  # ty: ignore[invalid-argument-type]
    check_encodable(spec, _run((("opts", unencodable("Opaque")),), ()))  # ty: ignore[invalid-argument-type]
    check_encodable(spec, _run((("n", encode(3)),), ("n",)))  # ty: ignore[invalid-argument-type]


# the components of a key -----------------------------------------------------------------------------------

COMPONENTS_ZESTFILE = """
    from pathlib import Path
    from zest import Out, Unkeyed, creates, needs, source

    files = source("data.txt")

    def dep(*, out: Out) -> Path:
        path = out / "d.txt"
        path.write_text("d")
        return path

    @creates("gen/{n}.txt")
    def build(n: int, name: str = "x", jobs: Unkeyed[int] = 1, *args, src: Path = Path("data.txt"),
              d=needs(dep), fs=needs(files), out: Out):
        Path("gen").mkdir(exist_ok=True)
        Path(f"gen/{n}.txt").write_text("x")
"""


def _entry_components(root: Path, task: str) -> set[str]:
    state = create_root(str(root))
    found: set[str] = set()
    for task_id in os.listdir(state.sub("cache")):
        for key in os.listdir(state.sub("cache", task_id)):
            entry = entries.read(state, task_id, key)
            if entry is not None and entry.header.task.endswith(f":{task}"):
                found |= set(entry.components)
    return found


def test_the_key_of_a_run_has_a_component_for_each_thing_that_decides_it(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "data.txt").write_text("data")
    (tmp_path / "Zestfile.py").write_text(textwrap.dedent(COMPONENTS_ZESTFILE))
    env = {**os.environ, "HOME": str(tmp_path / "home"), "XDG_CACHE_HOME": str(tmp_path / "home")}
    exe = str(Path(sys.executable).with_name("zest"))
    done = subprocess.run(
        [exe, "build", "n=3", "--", "a", "b"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert _entry_components(tmp_path, "build") == {
        "task",
        "key-format",
        "code",
        "version",
        "param:n",
        "param:name",
        "param:src",
        "args",
        "location:out",
        f"location:creates:{tmp_path / 'gen' / '3.txt'}",
        "content:src",
        "content:fs",
        "result:d",
        "result:fs",
    }


# the digest of a return value ------------------------------------------------------------------------------


def test_a_value_the_walk_cant_finish_is_compared_by_its_pickle_with_a_warning(monkeypatch):
    from zest.exec import capture, runtime
    from zest.frontend import walk

    warnings: list[str] = []
    monkeypatch.setattr(capture, "warn", warnings.append)
    item = SimpleNamespace(task=SimpleNamespace(locator=SimpleNamespace(name="deep")))

    def too_deep(*args):
        raise RecursionError

    monkeypatch.setattr(walk, "walk", too_deep)
    digest = runtime._value_digest(object(), "/base", b"pickled", item)  # ty: ignore[invalid-argument-type]
    import hashlib

    assert digest == hashlib.sha256(b"pickled").digest()
    assert len(warnings) == 1 and "`deep`" in warnings[0] and "pickle" in warnings[0]


def test_another_error_in_the_walk_isnt_hidden(monkeypatch):
    from zest.exec import runtime
    from zest.frontend import walk

    def broken(*args):
        raise ZeroDivisionError

    monkeypatch.setattr(walk, "walk", broken)
    with pytest.raises(ZeroDivisionError):
        runtime._value_digest(object(), "/base", b"pickled", SimpleNamespace())  # ty: ignore[invalid-argument-type]


# the typical duration of a task ---------------------------------------------------------------------------


def duration_planner(layout, exists: bool) -> Planner:
    workspace = SimpleNamespace(layout=layout, index=None, exists=exists)
    zestfiles = SimpleNamespace(specs={"t": SimpleNamespace(id="tid")})
    graph = SimpleNamespace(runs={"r": SimpleNamespace(task="t")})
    return Planner(zestfiles, graph, None, None, workspace, None, None)  # ty: ignore[invalid-argument-type]


def test_the_planner_gives_the_typical_duration_from_the_totals_file_of_the_task(layout):
    path = layout.sub("state", "tasks", "tid")
    os.makedirs(os.path.dirname(path))
    with open(path, "w") as f:
        json.dump({"format": usage.TOTALS_FORMAT, "typical_duration": 7.5}, f)
    assert duration_planner(layout, exists=True).typical_duration("r") == 7.5


def test_the_planner_gives_zero_when_the_project_has_no_zest_directory(layout):
    assert duration_planner(layout, exists=False).typical_duration("r") == 0.0
