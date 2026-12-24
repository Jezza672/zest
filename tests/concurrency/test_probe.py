"""The probe of the atomic operations the cache relies on passes on real filesystems and fails on one that replaces (J27)."""

import errno
import os
import sys

import faulty_fs
import pytest

from zest.state import atomic, fsprobe
from zest.state.errors import StateError

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")


@pytest.fixture
def faulty(monkeypatch):
    found = faulty_fs.FaultyFs()
    monkeypatch.setattr(atomic, "fs", found)
    return found


def test_the_probe_passes_on_the_filesystem_of_the_test_directory_and_leaves_nothing(tmp_path):
    fsprobe.probe(str(tmp_path))
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(not os.access("/dev/shm", os.W_OK), reason="no writable tmpfs at /dev/shm")
def test_the_probe_passes_on_a_tmpfs_directory(tmp_path):
    directory = f"/dev/shm/zest-probe-{os.getpid()}"
    os.mkdir(directory)
    try:
        fsprobe.probe(directory)
        assert os.listdir(directory) == []
    finally:
        os.rmdir(directory)


def test_the_probe_passes_through_a_faulty_filesystem_whose_faults_are_off(tmp_path, faulty):
    fsprobe.probe(str(tmp_path))
    assert os.listdir(tmp_path) == []


def test_the_probe_fails_when_a_hard_link_replaces_an_existing_name(tmp_path, faulty):
    faulty.replace_on_link()
    with pytest.raises(StateError, match="hard link"):
        fsprobe.probe(str(tmp_path))
    assert os.listdir(tmp_path) == []


def test_the_probe_fails_when_a_rename_replaces_a_non_empty_directory(tmp_path, faulty):
    faulty.replace_on_rename()
    with pytest.raises(StateError, match="rename"):
        fsprobe.probe(str(tmp_path))
    assert os.listdir(tmp_path) == []


def test_the_probe_fails_when_an_exclusive_create_opens_an_existing_file(tmp_path, faulty):
    faulty.ignore_exclusive()
    with pytest.raises(StateError, match="exclusive create"):
        fsprobe.probe(str(tmp_path))
    assert os.listdir(tmp_path) == []


def test_the_error_names_the_directory_and_tells_the_user_what_to_do(tmp_path, faulty):
    faulty.replace_on_link()
    with pytest.raises(StateError) as raised:
        fsprobe.probe(str(tmp_path))
    assert str(tmp_path) in str(raised.value)
    assert "local or standard network filesystem" in str(raised.value)


def test_the_probe_reports_an_operation_that_fails_as_a_state_error(tmp_path, faulty):
    faulty.estale(str(tmp_path / f"probe-{os.getpid()}" / "a"))
    with pytest.raises(StateError, match="exclusive create") as raised:
        fsprobe.probe(str(tmp_path))
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno == errno.ESTALE
