"""The state code stays correct on a filesystem that behaves as a network filesystem can.

`zest.state.atomic.fs` is the object the publishing calls go through. These tests replace it with `FaultyFs`, which
can serve stale `stat` results, report `EEXIST` for a hard link that has been made (a retransmitted request), hold
back the visibility of a rename, and raise `ESTALE`. A holder on another machine is a process whose claims name a
boot id that isn't this machine's, so it can only be judged by its heartbeat (wiki Architecture §6, *Claims*).
"""

import errno
import os
import signal
import sys
import time

import faulty_fs
import pytest
import workers

from zest.state import atomic, entries, live
from zest.state.layout import Layout

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")


@pytest.fixture
def faulty(monkeypatch):
    found = faulty_fs.FaultyFs()
    monkeypatch.setattr(atomic, "fs", found)
    return found


def listing(path):
    return sorted(os.listdir(path))


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# the fault injector ------------------------------------------------------------------------------------------


def test_stat_keeps_answering_with_the_frozen_attributes_until_they_are_refreshed(tmp_path, faulty):
    path = tmp_path / "f"
    path.write_bytes(b"one")
    faulty.freeze_attributes(str(path))
    path.write_bytes(b"three")
    assert faulty.stat(str(path)).st_size == 3
    assert faulty.lstat(str(path)).st_size == 3
    faulty.refresh_attributes()
    assert faulty.stat(str(path)).st_size == 5


def test_a_stale_path_fails_with_estale_for_the_given_number_of_calls(tmp_path, faulty):
    path = str(tmp_path / "f")
    faulty.estale(path, times=2)
    for _ in range(2):
        with pytest.raises(OSError) as raised:
            faulty.stat(path)
        assert raised.value.errno == errno.ESTALE
    with pytest.raises(FileNotFoundError):
        faulty.stat(path)


# a retransmitted request -------------------------------------------------------------------------------------


def test_a_create_exclusive_whose_link_reports_eexist_after_it_succeeded_leaves_the_whole_file(tmp_path, faulty):
    path = str(tmp_path / "shared")
    faulty.retransmit_links()
    assert atomic.create_exclusive(path, workers.payload(3)) is False  # the caller believes it lost
    assert workers.whole_payload((tmp_path / "shared").read_bytes()) == 3
    assert listing(tmp_path) == ["shared"]


def test_a_publish_link_whose_reply_was_lost_leaves_the_published_file_whole(tmp_path, faulty):
    mine = tmp_path / "mine"
    mine.write_bytes(workers.payload(4))
    faulty.retransmit_links()
    assert atomic.publish_link(str(mine), str(tmp_path / "shared")) is False
    assert workers.whole_payload((tmp_path / "shared").read_bytes()) == 4


def test_an_entry_stored_when_the_link_reports_eexist_is_whole_and_leaves_nothing_in_tmp(tmp_path, faulty):
    layout = Layout(str(tmp_path))
    faulty.retransmit_links()
    stored = entries.store(layout, workers.new_entry(5))
    assert stored.published is False  # a lost win costs a later run that recomputes the entry, nothing else
    found = entries.read(layout, workers.TASK_ID, workers.KEY)
    assert found is not None and workers.whole_payload(found.value) == 5
    assert listing(layout.tmp) == []
    assert entries.store(layout, workers.new_entry(6)).published is False  # the entry that is there stays
    found = entries.read(layout, workers.TASK_ID, workers.KEY)
    assert found is not None and workers.whole_payload(found.value) == 5


def test_entries_stored_by_many_processes_that_each_see_a_retransmit_are_published_at_most_once_and_whole(tmp_path):
    layout = Layout(str(tmp_path))
    stored, read = workers.run_crew(
        [(workers.faulty_entry_writer, (str(tmp_path), 1))] * 6,
        [(workers.entry_reader, (str(tmp_path), 0))] * 2,
    )
    winners = [index for index, published in stored if published]
    assert len(winners) <= 1
    found = entries.read(layout, workers.TASK_ID, workers.KEY)
    assert found is not None and workers.whole_payload(found.value) in range(6)
    for seen in read:
        assert None not in seen
    assert listing(layout.tmp) == []


# a rename that isn't visible yet -----------------------------------------------------------------------------


def test_a_write_whose_rename_isnt_visible_yet_leaves_the_old_whole_content_for_readers(tmp_path, faulty):
    path = tmp_path / "shared"
    path.write_bytes(workers.payload(1))
    faulty.delay_renames()
    atomic.write_atomic(str(path), workers.payload(2))
    assert workers.whole_payload(path.read_bytes()) == 1
    faulty.make_visible()
    assert workers.whole_payload(path.read_bytes()) == 2
    assert listing(tmp_path) == ["shared"]


def test_writes_that_become_visible_in_order_leave_the_last_one(tmp_path, faulty):
    path = tmp_path / "shared"
    faulty.delay_renames()
    for index in range(3):
        atomic.write_atomic(str(path), workers.payload(index))
    assert not path.exists()  # a reader that comes before any rename is visible sees no file
    faulty.make_visible()
    assert workers.whole_payload(path.read_bytes()) == 2
    assert listing(tmp_path) == ["shared"]


def test_a_heartbeat_whose_rename_isnt_visible_looks_stopped_after_the_timeout_and_alive_when_it_is(tmp_path, faulty):
    layout = Layout(str(tmp_path))
    os.makedirs(layout.live)
    beat = live.Heartbeat(os.path.join(layout.live, "beat"))
    atomic.write_atomic(beat.path, b"first")
    clock = FakeClock()
    observer = live.Observer(layout, clock=clock, timeout=10.0)
    assert not observer.stalled("beat", live.read_beat(layout, "beat"))
    faulty.delay_renames()
    for _ in range(3):
        clock.now += 4
        beat._beat()
    assert observer.stalled("beat", live.read_beat(layout, "beat"))  # the safe side: the holder is judged stopped
    faulty.make_visible()
    assert not observer.stalled("beat", live.read_beat(layout, "beat"))


# stale attributes --------------------------------------------------------------------------------------------


def test_a_heartbeat_is_read_by_opening_it_so_stale_attributes_dont_make_a_live_holder_look_stopped(tmp_path, faulty):
    layout = Layout(str(tmp_path))
    os.makedirs(layout.live)
    beat = live.Heartbeat(os.path.join(layout.live, "beat"))
    atomic.write_atomic(beat.path, b"first")
    faulty.freeze_attributes(beat.path)
    clock = FakeClock()
    observer = live.Observer(layout, clock=clock, timeout=10.0)
    assert not observer.stalled("beat", live.read_beat(layout, "beat"))
    for _ in range(5):
        clock.now += 8
        beat._beat()
        assert not observer.stalled("beat", live.read_beat(layout, "beat"))
    assert faulty.stat(beat.path).st_size == len(b"first")  # the cached attributes never changed


@pytest.mark.slow
def test_a_holder_on_another_machine_is_alive_while_its_heartbeat_changes_and_stopped_after_it_ends(
    tmp_path, monkeypatch, faulty
):
    timeout = 1.5
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, str(timeout))
    layout = Layout(str(tmp_path))
    ready = workers.CONTEXT.Event()
    process = workers.CONTEXT.Process(
        target=workers.other_machine_heartbeat, args=(str(tmp_path), "other", ready), daemon=True
    )
    process.start()
    try:
        assert ready.wait(30)
        assert process.pid is not None
        faulty.freeze_attributes(os.path.join(layout.live, "other"))
        observer = live.Observer(layout, timeout=timeout)
        who = live.Identity("another-boot", "another-namespace", process.pid, -1, "other")
        assert not observer.same_machine(who)  # the process exists here, but its identity says it doesn't
        end = time.monotonic() + 2.5 * timeout
        while time.monotonic() < end:
            assert observer.alive(who)
            time.sleep(0.05)
        os.kill(process.pid, signal.SIGKILL)
        process.join(10)
        killed = time.monotonic()
        deadline = killed + 20
        while observer.alive(who):
            assert time.monotonic() < deadline, "the heartbeat of a killed holder never counted as stopped"
            time.sleep(0.05)
        assert time.monotonic() - killed >= timeout - 0.5  # it had to see the heartbeat stand still that long
    finally:
        if process.is_alive():
            process.kill()
        process.join()


# a stale file handle -----------------------------------------------------------------------------------------


def test_a_write_to_a_file_that_was_replaced_fails_with_estale_and_leaves_the_old_content_and_no_scratch(
    tmp_path, faulty
):
    path = tmp_path / "shared"
    path.write_bytes(workers.payload(1))
    faulty.estale(str(path))
    with pytest.raises(OSError) as raised:
        atomic.write_atomic(str(path), workers.payload(2))
    assert raised.value.errno == errno.ESTALE
    assert workers.whole_payload(path.read_bytes()) == 1
    assert listing(tmp_path) == ["shared"]
    atomic.write_atomic(str(path), workers.payload(2))  # the next attempt works
    assert workers.whole_payload(path.read_bytes()) == 2


def test_a_heartbeat_that_gets_estale_goes_on_and_the_next_beat_is_written(tmp_path, faulty):
    layout = Layout(str(tmp_path))
    os.makedirs(layout.live)
    beat = live.Heartbeat(os.path.join(layout.live, "beat"))
    atomic.write_atomic(beat.path, b"first")
    faulty.estale(beat.path)
    beat._beat()  # the rewrite fails and the heartbeat doesn't
    assert (tmp_path / ".zest" / "live" / "beat").read_bytes() == b"first"
    beat._beat()
    assert b"counter 2" in (tmp_path / ".zest" / "live" / "beat").read_bytes()
    assert listing(layout.live) == ["beat"]


def test_an_entry_whose_name_is_stale_isnt_stored_and_leaves_nothing_in_tmp_and_a_retry_stores_it(tmp_path, faulty):
    layout = Layout(str(tmp_path))
    faulty.estale(entries.entry_path(layout, workers.TASK_ID, workers.KEY))
    with pytest.raises(OSError) as raised:
        entries.store(layout, workers.new_entry(1))
    assert raised.value.errno == errno.ESTALE
    assert entries.read(layout, workers.TASK_ID, workers.KEY) is None
    assert listing(layout.tmp) == []
    assert entries.store(layout, workers.new_entry(1)).published is True
    found = entries.read(layout, workers.TASK_ID, workers.KEY)
    assert found is not None and workers.whole_payload(found.value) == 1
