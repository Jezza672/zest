"""What a workspace does at the end of an invocation about the size of the cache: the usage record, eviction and the
tidy-up."""

import os

import pytest

from zest.core.resources import Capacity
from zest.exec import procs
from zest.session import workspace as session_workspace
from zest.state import entries, layout, logs, tidy, usage

ONE_CPU = Capacity({"cpus": 1})


@pytest.fixture(autouse=True)
def fake_executor(monkeypatch):
    """Replaces the executor, so no worker starts, and records the tidy-ups that are started."""

    class Executor:
        settled = True

        def __init__(self, *args):
            pass

        def prestart(self):
            pass

        def close(self, stop=False):
            pass

    started = []
    monkeypatch.setattr(session_workspace, "LocalExecutor", Executor)
    monkeypatch.setattr(procs, "subreap", lambda: False)
    monkeypatch.setattr(procs, "stop_orphans", lambda *a, **k: None)
    monkeypatch.setattr(tidy, "spawn", started.append)
    return started


def store(lay, tmp_path, task, key, size, duration):
    source = tmp_path / f"src-{key}"
    source.write_bytes(b"x" * size)
    out = entries.OutFile("f", entries.FileKind.FILE, 0o644, size, b"d" * 32, None, str(source))
    new = entries.NewEntry(
        f"/p/Zestfile.py:{task}", task, key, (), b"r" * 32, duration, 1.0, None, (), b"v", (), {},
        [entries.OutLocation(str(tmp_path / "out"), (out,))],
    )  # fmt: skip
    return entries.store(lay, new).size


def test_the_usage_record_has_the_entries_used_stored_and_the_logs_written(tmp_path):
    root = str(tmp_path / "project")
    with session_workspace.Workspace(root, ONE_CPU) as workspace:
        workspace.executor  # noqa: B018 -- creates `.zest/`
        size = store(workspace.layout, tmp_path, "t", "aa", 100, 2.0)
        workspace.used.append(usage.Used("t/zz", 3.0))
        workspace.stored.append(usage.Added("t/aa", size, 2.0))
        workspace.tasks["t"] = "/p/Zestfile.py:t"
        workspace.ran.append("run-1")
        os.makedirs(workspace.layout.sub("logs"))
        with open(logs.stored_path(workspace.layout, f"{workspace.id}-run-1"), "wb") as f:
            f.write(b"log")
        invocation = workspace.id
    record = usage.read(os.path.join(root, ".zest", "usage", invocation))
    assert record is not None
    assert record.used == (usage.Used("t/zz", 3.0),)
    assert record.added == (usage.Added("t/aa", size, 2.0),)
    assert record.logs_added == (usage.Sized(f"{invocation}-run-1", entries.BLOCK),)
    assert record.tasks == (("t", "/p/Zestfile.py:t"),)


def test_an_invocation_that_takes_the_cache_over_its_size_evicts_down_to_the_low_water_mark(tmp_path):
    root = str(tmp_path / "project")
    limit = 100_000
    with session_workspace.Workspace(root, ONE_CPU, limit) as workspace:
        workspace.executor  # noqa: B018 -- creates `.zest/`
        for key, duration in (("aa", 1.0), ("bb", 2.0), ("cc", 3.0)):
            size = store(workspace.layout, tmp_path, "t", key, 40_000, duration)
            workspace.stored.append(usage.Added(f"t/{key}", size, duration))
        workspace.tasks["t"] = "/p/Zestfile.py:t"
        where = workspace.layout
    assert usage.cache_size(where) <= limit * 0.8
    assert os.listdir(where.sub("cache", "t")) == ["cc"]
    assert os.path.exists(where.sub("usage", workspace.id + ".evicted"))


def test_a_cache_under_its_size_is_left_alone(tmp_path):
    root = str(tmp_path / "project")
    with session_workspace.Workspace(root, ONE_CPU) as workspace:
        workspace.executor  # noqa: B018 -- creates `.zest/`
        size = store(workspace.layout, tmp_path, "t", "aa", 100, 1.0)
        workspace.stored.append(usage.Added("t/aa", size, 1.0))
    assert os.path.exists(workspace.layout.sub("cache", "t", "aa"))


def test_a_tidy_up_is_started_when_one_is_due_and_not_before(tmp_path, fake_executor):
    root = str(tmp_path / "project")
    with session_workspace.Workspace(root, ONE_CPU) as workspace:
        workspace.executor  # noqa: B018 -- creates `.zest/`
    assert fake_executor == []
    created = layout.created_at(workspace.layout)
    with open(workspace.layout.sub("state", "probed"), "w") as f:
        f.write(f"created {created - 2 * tidy.DAY}\n")
    with session_workspace.Workspace(root, ONE_CPU) as second:
        second.executor  # noqa: B018 -- already created
    assert fake_executor == [root]


def test_a_read_only_dot_zest_doesnt_fail_the_invocation(tmp_path, monkeypatch):
    root = str(tmp_path / "project")

    def full(*args, **kwargs):
        raise OSError("no space left")

    monkeypatch.setattr(usage, "write", full)
    with session_workspace.Workspace(root, ONE_CPU) as workspace:
        workspace.executor  # noqa: B018 -- creates `.zest/`
