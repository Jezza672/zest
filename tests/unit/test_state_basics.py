"""Publishing helpers, the filesystem probe, `.zest/` creation and log framing."""

import json
import os
from pathlib import Path

import pytest

from zest.state import atomic, fsprobe, layout, logs, usage
from zest.state.errors import StateError


def test_write_atomic_replaces_and_leaves_no_temporary(tmp_path):
    target = str(tmp_path / "f")
    atomic.write_atomic(target, b"one")
    atomic.write_atomic(target, b"two")
    assert Path(target).read_bytes() == b"two"
    assert os.listdir(tmp_path) == ["f"]


def test_create_exclusive_has_one_winner(tmp_path):
    target = str(tmp_path / "f")
    assert atomic.create_exclusive(target, b"first") is True
    assert atomic.create_exclusive(target, b"second") is False
    assert Path(target).read_bytes() == b"first"
    assert os.listdir(tmp_path) == ["f"]


def test_publish_link_and_publish_dir_do_not_replace(tmp_path):
    (tmp_path / "a").write_text("a")
    (tmp_path / "b").write_text("b")
    assert atomic.publish_link(str(tmp_path / "a"), str(tmp_path / "c")) is True
    assert atomic.publish_link(str(tmp_path / "b"), str(tmp_path / "c")) is False
    for name in ("d1", "d2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "x").write_text(name)
    assert atomic.publish_dir(str(tmp_path / "d1"), str(tmp_path / "d2")) is False
    (tmp_path / "e").mkdir()
    assert atomic.publish_dir(str(tmp_path / "d1"), str(tmp_path / "e")) is True


def test_move_to_trash(tmp_path):
    (tmp_path / "x").write_text("x")
    moved = atomic.move_to_trash(str(tmp_path / "trash"), str(tmp_path / "x"))
    assert os.path.exists(moved) and not (tmp_path / "x").exists()


def test_the_probe_passes_here_and_leaves_nothing(tmp_path):
    fsprobe.probe(str(tmp_path))
    assert os.listdir(tmp_path) == []


class ReplacingLinks:
    """A filesystem whose hard link replaces an existing name, as some FUSE and network ones do."""

    def __getattr__(self, name):
        return getattr(os, name)

    def link(self, src, dst):
        if os.path.exists(dst):
            os.unlink(dst)
        os.link(src, dst)


class ReplacingRenames(ReplacingLinks):
    def link(self, src, dst):
        os.link(src, dst)

    def rename(self, src, dst):
        if os.path.isdir(dst):
            for name in os.listdir(dst):
                os.unlink(os.path.join(dst, name))
            os.rmdir(dst)
        os.rename(src, dst)


@pytest.mark.parametrize("fs", [ReplacingLinks(), ReplacingRenames()], ids=["link", "rename"])
def test_the_probe_fails_on_a_filesystem_that_replaces(tmp_path, monkeypatch, fs):
    monkeypatch.setattr(atomic, "fs", fs)
    with pytest.raises(StateError, match="doesn't support"):
        fsprobe.probe(str(tmp_path))


def test_ensure_creates_zest_once_with_its_marker_files(tmp_path):
    lay = layout.ensure(str(tmp_path))
    assert (tmp_path / ".zest" / ".gitignore").read_text() == "*\n"
    assert (tmp_path / ".zest" / "CACHEDIR.TAG").read_bytes().startswith(b"Signature: 8a477f59")
    assert os.path.exists(lay.sub("state", "probed"))
    assert os.listdir(lay.tmp) == []
    layout.ensure(str(tmp_path))  # a second call changes nothing


def test_snapshot_round_trip(tmp_path):
    lay = layout.ensure(str(tmp_path))
    layout.store_snapshot(lay, "abc", b"def f(): pass\n")
    layout.store_snapshot(lay, "abc", b"ignored")
    assert layout.read_snapshot(lay, "abc") == b"def f(): pass\n"


def test_log_records_round_trip_and_partial_ones_wait(tmp_path):
    path = str(tmp_path / "log")
    writer = logs.LogWriter(path)
    writer.write(logs.LogKind.STDOUT, b"hello\n")
    writer.write(logs.LogKind.QUIET_STDOUT, b"secret\n")
    writer.write(logs.LogKind.WARNING, b"careful")
    writer.close()
    records = logs.read_all(path)
    assert [(r.kind, r.data) for r in records] == [
        (logs.LogKind.STDOUT, b"hello\n"),
        (logs.LogKind.QUIET_STDOUT, b"secret\n"),
        (logs.LogKind.WARNING, b"careful"),
    ]
    assert [r.quiet for r in records] == [False, True, False]
    raw = Path(path).read_bytes()
    parsed, used = logs.parse(raw[:-3])
    assert len(parsed) == 2 and used < len(raw) - 3
    assert logs.parse(raw[used:])[0][0].data == b"careful"


def test_empty_writes_leave_no_record(tmp_path):
    writer = logs.LogWriter(str(tmp_path / "log"))
    writer.write(logs.LogKind.STDOUT, b"")
    writer.close()
    assert logs.read_all(str(tmp_path / "log")) == []


def test_the_typical_duration_comes_from_the_tasks_totals_and_is_zero_without_them(tmp_path):
    found = layout.Layout(str(tmp_path))
    assert usage.typical_duration(found, "task") == 0.0
    path = found.sub("state", "tasks", "task")
    os.makedirs(os.path.dirname(path))
    with open(path, "w") as f:
        json.dump({"format": usage.TOTALS_FORMAT, "typical_duration": 12.5}, f)
    assert usage.typical_duration(found, "task") == 12.5
