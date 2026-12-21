"""The rerun command, the workspace's cleanup, the runtime's Zestfile cache."""

import os

import pytest

from zest.core.ir import Locator
from zest.core.resources import CPUS, Capacity
from zest.exec import protocol
from zest.exec.runtime import Runtime
from zest.session.events import RunEvents
from zest.state import layout
from zest.surfaces import args as argmod
from zest.surfaces import reports

ONE_CPU = Capacity({CPUS: 1})


def rerun(argv, typed, given=(), passthrough=False):
    """The command line `RunEvents` words for a task, given the command line `argv`."""
    events = RunEvents(None, None, argmod.parse(argv), None, None, None, None, {})  # ty: ignore[invalid-argument-type]
    found = events._rerun(typed, tuple(given), passthrough)
    return reports.rerun_command(found.task, found.given, found.directory, found.passthrough)


def test_rerun_keeps_the_path_as_typed():
    assert rerun(["d:same"], "d:same") == "zest d:same"
    assert rerun(["task"], "task") == "zest task"


def test_rerun_keeps_the_directory_flag():
    assert rerun(["-C", "sub dir", "t"], "t") == "zest -C 'sub dir' t"


def test_rerun_repeats_the_values_and_the_arguments_after_the_double_dash_when_asked():
    assert rerun(["t", "--", "a b"], "t", ["x=1"], passthrough=True) == "zest t x=1 -- 'a b'"
    assert rerun(["t", "--", "a b"], "t", ["x=1"]) == "zest t x=1"


def test_a_rerun_without_values_is_just_the_task():
    assert reports.rerun_command("t", (), "", ()) == "zest t"


def snapshot_item(root, path, source, task):
    lay = layout.Layout(root)
    digest = layout_digest(source)
    os.makedirs(os.path.dirname(lay.snapshot(digest)), exist_ok=True)
    with open(lay.snapshot(digest), "wb") as f:
        f.write(source)
    module = "zest.zestfiles.__root__"
    snap = protocol.Snapshot(module, path, digest)
    return protocol.WorkItem(
        invocation="i",
        run="r",
        task=protocol.TaskRef(f"{path}:{task}", Locator(path, module, task), (snap,)),
        log=os.path.join(root, "log"),
    ), digest


def layout_digest(source):
    import hashlib

    return hashlib.sha256(source).hexdigest()


def test_runtime_reloads_a_zestfile_whose_source_changed(tmp_path):
    from zest.frontend import importhook

    root = str(tmp_path.resolve())
    path = os.path.join(root, "Zestfile.py")
    runtime = Runtime(root)
    try:
        first, digest_one = snapshot_item(root, path, b"def t():\n    return 1\n", "t")
        second, digest_two = snapshot_item(root, path, b"def t():\n    return 2\n", "t")
        assert runtime._task(first)() == 1
        assert runtime._task(second)() == 2
        assert runtime._task(first)() == 1
        assert set(runtime._loaded) == {digest_one, digest_two}
    finally:
        importhook._State.root = None
        importhook._State.sources.clear()
        importhook._State.executed.clear()
        import sys

        for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
            del sys.modules[name]


def fake_executor(events, stops):
    """An executor class that records its calls and the `stop` it was closed with."""

    class Executor:
        settled = True

        def __init__(self, *args):
            pass

        def prestart(self):
            pass

        def close(self, stop=False):
            events.append("close")
            stops.append(stop)

    return Executor


def test_closing_the_workspace_stops_processes_left_behind_after_the_executor_closes(monkeypatch, tmp_path):
    from zest.exec import procs
    from zest.session import workspace as session_workspace

    events, stops = [], []
    monkeypatch.setattr(session_workspace, "LocalExecutor", fake_executor(events, stops))
    monkeypatch.setattr(procs, "subreap", lambda: False)
    monkeypatch.setattr(procs, "stop_orphans", lambda *a: events.append("orphans"))
    with session_workspace.Workspace(str(tmp_path), ONE_CPU) as workspace:
        workspace.executor  # noqa: B018 -- starts the executor
    assert events == ["close", "orphans"]
    assert stops == [False]


def test_an_interrupted_workspace_tells_the_executor_to_stop_busy_workers(monkeypatch, tmp_path):
    from zest.exec import procs
    from zest.session import workspace as session_workspace

    events, stops = [], []
    monkeypatch.setattr(session_workspace, "LocalExecutor", fake_executor(events, stops))
    monkeypatch.setattr(procs, "subreap", lambda: False)
    monkeypatch.setattr(procs, "stop_orphans", lambda *a: events.append("orphans"))
    with pytest.raises(KeyboardInterrupt), session_workspace.Workspace(str(tmp_path), ONE_CPU) as workspace:
        workspace.executor  # noqa: B018 -- starts the executor
        raise KeyboardInterrupt
    assert stops == [True]
