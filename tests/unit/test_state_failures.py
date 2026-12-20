"""Failures of the filesystem become StateError; atomic helpers and the log writer under partial writes."""

import errno
import os

import pytest

from zest.state import atomic, fsprobe, layout, logs
from zest.state.errors import StateError


class FaultyFs:
    """`os`, except that chosen operations raise OSError."""

    def __init__(self, **faults):
        self.faults = faults

    def __getattr__(self, name):
        if name in self.faults:

            def fail(*args, **kwargs):
                raise OSError(self.faults[name], os.strerror(self.faults[name]))

            return fail
        return getattr(os, name)


@pytest.mark.parametrize("operation", ["link", "mkdir", "open", "makedirs"])
def test_probe_turns_an_os_error_into_a_state_error(tmp_path, monkeypatch, operation):
    monkeypatch.setattr(atomic, "fs", FaultyFs(**{operation: errno.EPERM}))
    with pytest.raises(StateError) as info:
        fsprobe.probe(str(tmp_path))
    message = str(info.value)
    assert str(tmp_path) in message
    assert "Operation not permitted" in message
    assert "check" in message


def test_probe_reports_a_rename_that_fails_with_an_unexpected_error(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "fs", FaultyFs(rename=errno.EPERM))
    with pytest.raises(StateError, match="rename"):
        fsprobe.probe(str(tmp_path))


def test_probe_names_the_failing_operation(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "fs", FaultyFs(link=errno.ENOTSUP))
    with pytest.raises(StateError, match="hard link"):
        fsprobe.probe(str(tmp_path))


def test_ensure_reports_a_read_only_project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    root.chmod(0o500)
    try:
        if os.access(root, os.W_OK):
            pytest.skip("permissions aren't enforced here")
        with pytest.raises(StateError) as info:
            layout.ensure(str(root))
        assert str(root / ".zest") in str(info.value)
    finally:
        root.chmod(0o700)


def test_ensure_reports_a_failing_exclusive_create(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "fs", FaultyFs(link=errno.EPERM))
    with pytest.raises(StateError) as info:
        layout.ensure(str(tmp_path))
    assert str(tmp_path / ".zest") in str(info.value)


def test_ensure_excludes_a_new_dot_zest_from_backups_once(tmp_path, monkeypatch):
    from zest.platform import adapter

    excluded = []
    monkeypatch.setattr(adapter, "exclude_from_backup", excluded.append)
    layout.ensure(str(tmp_path))
    layout.ensure(str(tmp_path))
    assert excluded == [str(tmp_path / ".zest")]


def test_temporary_names_differ_between_calls_and_name_the_host(tmp_path):
    first = atomic._tmp_name(str(tmp_path / "x"))
    second = atomic._tmp_name(str(tmp_path / "x"))
    assert first != second
    assert atomic._HOST in first


def test_create_exclusive_removes_its_temporary_file_when_the_write_fails(tmp_path, monkeypatch):
    class Failing(FaultyFs):
        def write(self, fd, data):
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(atomic, "fs", Failing())
    with pytest.raises(OSError, match="No space"):
        atomic.create_exclusive(str(tmp_path / "x"), b"data")
    assert os.listdir(tmp_path) == []


def test_create_exclusive_reports_who_created_the_file(tmp_path):
    path = str(tmp_path / "x")
    assert atomic.create_exclusive(path, b"one") is True
    assert atomic.create_exclusive(path, b"two") is False
    with open(path, "rb") as f:
        assert f.read() == b"one"
    assert os.listdir(tmp_path) == ["x"]


def test_log_writer_writes_a_whole_record_after_short_writes(tmp_path, monkeypatch):
    real_write = os.write

    def short_write(fd, data):
        return real_write(fd, bytes(data)[:5])

    path = str(tmp_path / "log")
    writer = logs.LogWriter(path)
    monkeypatch.setattr(os, "write", short_write)
    writer.write(logs.LogKind.STDOUT, b"hello world, this is longer than five bytes")
    monkeypatch.undo()
    writer.close()
    records = logs.read_all(path)
    assert [(r.kind, r.data) for r in records] == [
        (logs.LogKind.STDOUT, b"hello world, this is longer than five bytes")
    ]
