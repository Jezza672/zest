"""The invocation's rerun hint, the runtime's Zestfile cache and per-module ownership resets."""

import os

from zest.core.ir import Locator
from zest.exec import protocol
from zest.exec.runtime import Runtime
from zest.frontend import ownership
from zest.session.invocation import Invocation
from zest.state import layout
from zest.surfaces import args as argmod


def make(argv):
    return Invocation(argmod.parse(argv), console=None)


def test_rerun_keeps_the_path_as_typed():
    assert make(["d:same"])._rerun("d:same") == "zest d:same"
    assert make(["task"])._rerun("task") == "zest task"


def test_rerun_keeps_the_directory_flag():
    assert make(["-C", "sub dir", "t"])._rerun("t") == "zest -C 'sub dir' t"


def test_reset_clears_only_the_given_owner():
    ownership.reset()
    ownership.next_index("zest.zestfiles.a")
    ownership.next_index("zest.zestfiles.a")
    ownership.next_index("zest.zestfiles.b")
    ownership.reset("zest.zestfiles.a")
    assert ownership.next_index("zest.zestfiles.a") == 0
    assert ownership.next_index("zest.zestfiles.b") == 1
    ownership.reset()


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


def test_finish_stops_processes_left_behind_after_the_executor_closes(monkeypatch):
    from zest.exec import procs

    events = []

    class Executor:
        def close(self, stop=False):
            events.append("close")

    inv = make(["t"])
    inv.executor = Executor()
    monkeypatch.setattr(procs, "stop_orphans", lambda *a: events.append("orphans"))
    inv.finish()
    assert events == ["close", "orphans"]


def test_loading_a_zestfile_keeps_other_owners_creation_indexes(tmp_path):
    from zest.frontend import importhook, loader

    root = str(tmp_path.resolve())
    path = os.path.join(root, "Zestfile.py")
    with open(path, "w") as f:
        f.write("def t():\n    pass\n")
    ownership.reset()
    ownership.next_index("zest.zestfiles.other")
    try:
        loader.load(root, path)
        assert ownership.next_index("zest.zestfiles.other") == 1
    finally:
        ownership.reset()
        importhook._State.root = None
        importhook._State.sources.clear()
        importhook._State.executed.clear()
        import sys

        for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
            del sys.modules[name]
