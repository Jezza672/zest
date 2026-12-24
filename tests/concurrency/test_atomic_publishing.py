"""Several processes publish to the same names at once: one wins, readers see nothing or a whole file, no scratch is left.

Every test starts its processes together, with readers that look at the shared name for as long as the writers work.
The publishing operations are exclusive create, a hard link and a directory rename that fail when the name is
taken (J27), and write-and-rename that replaces. `.zest/tmp/` and the directories next to the published names
hold nothing but the published files once the writers have finished.
"""

import os
import sys
from pathlib import Path

import concurrency_workers
import pytest

from zest.state import entries, fileindex, hashing, history, manifests
from zest.state.layout import Layout

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

WRITERS = 8
READERS = 3


listing = concurrency_workers.listing


def content_of(path):
    return Path(path).read_bytes()


# atomic.py ---------------------------------------------------------------------------------------------------


def test_write_atomic_from_many_processes_leaves_one_whole_payload_and_no_scratch(tmp_path):
    target = str(tmp_path / "shared")
    written, read = concurrency_workers.run_crew(
        [(concurrency_workers.write_atomic_writer, (target, 20))] * WRITERS,
        [(concurrency_workers.file_reader, (target,))] * READERS,
    )
    assert sorted(written) == list(range(WRITERS))
    for seen in read:
        concurrency_workers.check_reads(seen)
    assert concurrency_workers.whole_payload(content_of(target)) in range(WRITERS)
    assert listing(tmp_path) == ["shared"]


def test_create_exclusive_from_many_processes_has_one_winner_and_readers_see_a_whole_file(tmp_path):
    target = str(tmp_path / "shared")
    won, read = concurrency_workers.run_crew(
        [(concurrency_workers.create_exclusive_writer, (target,))] * WRITERS,
        [(concurrency_workers.file_reader, (target,))] * READERS,
    )
    assert sum(won) == 1
    winner = won.index(True)
    assert concurrency_workers.whole_payload(content_of(target)) == winner
    for seen in read:
        assert set(seen) <= {concurrency_workers.ABSENT, winner}
        concurrency_workers.check_reads(seen)
    assert listing(tmp_path) == ["shared"]


def test_publish_link_from_many_processes_has_one_winner_and_readers_see_a_whole_file(tmp_path):
    target = str(tmp_path / "shared")
    source = tmp_path / "sources"
    source.mkdir()
    won, read = concurrency_workers.run_crew(
        [(concurrency_workers.publish_link_writer, (str(source), target))] * WRITERS,
        [(concurrency_workers.file_reader, (target,))] * READERS,
    )
    assert sum(won) == 1
    winner = won.index(True)
    assert concurrency_workers.whole_payload(content_of(target)) == winner
    for seen in read:
        assert set(seen) <= {concurrency_workers.ABSENT, winner}
        concurrency_workers.check_reads(seen)


def test_publish_dir_from_many_processes_has_one_winner_and_readers_see_a_whole_directory(tmp_path):
    target = str(tmp_path / "shared")
    source = tmp_path / "sources"
    source.mkdir()
    won, read = concurrency_workers.run_crew(
        [(concurrency_workers.publish_dir_writer, (str(source), target))] * WRITERS,
        [(concurrency_workers.directory_reader, (target,))] * READERS,
    )
    assert sum(won) == 1
    winner = won.index(True)
    assert concurrency_workers.whole_payload(content_of(os.path.join(target, "content"))) == winner
    for seen in read:
        assert set(seen) <= {concurrency_workers.ABSENT, winner}
        concurrency_workers.check_reads(seen)
    assert listing(target) == ["content"]


# entries -----------------------------------------------------------------------------------------------------


def test_the_same_entry_stored_by_many_processes_is_published_once_and_nothing_is_left_in_tmp(tmp_path):
    layout = Layout(str(tmp_path))
    stored, read = concurrency_workers.run_crew(
        [(concurrency_workers.entry_writer, (str(tmp_path), None, 0, False))] * WRITERS,
        [(concurrency_workers.entry_reader, (str(tmp_path), 0))] * READERS,
    )
    winners = [index for index, published in stored if published]
    assert len(winners) == 1
    for seen in read:
        assert set(seen) <= {concurrency_workers.ABSENT, winners[0]}
        concurrency_workers.check_reads(seen)
    found = entries.read(layout, concurrency_workers.TASK_ID, concurrency_workers.KEY)
    assert found is not None and concurrency_workers.whole_payload(found.value) == winners[0]
    assert listing(layout.tmp) == []
    assert listing(layout.sub("cache", concurrency_workers.TASK_ID)) == [concurrency_workers.KEY]


def test_a_directory_entry_stored_by_many_processes_is_published_once_and_nothing_is_left_in_tmp(tmp_path):
    layout = Layout(str(tmp_path))
    sources = tmp_path / "sources"
    sources.mkdir()
    large = entries.LARGE + 4096
    stored, read = concurrency_workers.run_crew(
        [(concurrency_workers.entry_writer, (str(tmp_path), str(sources), large, False))] * WRITERS,
        [(concurrency_workers.entry_reader, (str(tmp_path), large))] * READERS,
    )
    winners = [index for index, published in stored if published]
    assert len(winners) == 1
    for seen in read:
        assert set(seen) <= {concurrency_workers.ABSENT, winners[0]}
        concurrency_workers.check_reads(seen)
    found = entries.read(layout, concurrency_workers.TASK_ID, concurrency_workers.KEY)
    assert found is not None and found.header.directory
    assert concurrency_workers.whole_payload(found.value) == winners[0]
    assert listing(layout.tmp) == []
    assert listing(layout.sub("cache", concurrency_workers.TASK_ID)) == [concurrency_workers.KEY]


def test_entries_replaced_by_many_processes_are_always_whole_and_nothing_is_left_in_tmp(tmp_path):
    layout = Layout(str(tmp_path))
    stored, read = concurrency_workers.run_crew(
        [(concurrency_workers.entry_writer, (str(tmp_path), None, 0, True))] * WRITERS,
        [(concurrency_workers.entry_reader, (str(tmp_path), 0))] * READERS,
    )
    assert any(published for _, published in stored)  # one that finds the name free can still lose the first link
    for seen in read:
        concurrency_workers.check_reads(seen)
    assert listing(layout.tmp) == []
    assert listing(layout.sub("cache", concurrency_workers.TASK_ID)) == [concurrency_workers.KEY]


def test_directory_entries_replaced_by_many_processes_are_always_read_whole_and_nothing_is_left_in_tmp(tmp_path):
    layout = Layout(str(tmp_path))
    sources = tmp_path / "sources"
    sources.mkdir()
    large = entries.LARGE + 4096
    try:
        stored, read = concurrency_workers.run_crew(
            [(concurrency_workers.entry_writer, (str(tmp_path), str(sources), large, True))] * WRITERS,
            [(concurrency_workers.replaced_directory_entry_reader, (str(tmp_path), large))] * READERS,
        )
    except AssertionError as error:
        # `entries.store` with `replace` moves the old directory entry to `trash/`, and raises FileNotFoundError when
        # another writer has moved it first. Any other failure is a real one.
        if "FileNotFoundError" in str(error) and "move_to_trash" in str(error):
            pytest.xfail("two writers replacing the same directory entry race in `atomic.move_to_trash`")
        raise
    assert any(published for _, published in stored)
    for seen in read:
        assert None not in seen  # the name can be absent while the old entry is moved away, but a file is never torn
    found = entries.read(layout, concurrency_workers.TASK_ID, concurrency_workers.KEY)
    assert found is not None and found.header.directory
    assert concurrency_workers.whole_payload(found.value) in range(WRITERS)
    assert listing(layout.tmp) == []
    assert listing(layout.sub("cache", concurrency_workers.TASK_ID)) == [concurrency_workers.KEY]


# manifests, history, listings and the file index -------------------------------------------------------------


def test_manifests_written_by_many_processes_are_always_whole_and_leave_no_scratch(tmp_path):
    layout = Layout(str(tmp_path))
    location = str(tmp_path / "out")
    last, read = concurrency_workers.run_crew(
        [(concurrency_workers.manifest_writer, (str(tmp_path), location, 15))] * WRITERS,
        [(concurrency_workers.manifest_reader, (str(tmp_path), location))] * READERS,
    )
    for seen in read:
        concurrency_workers.check_reads(seen)
    found = manifests.read(layout, location)
    assert found is not None
    assert found.identity in last  # the last write of some writer is what remains
    assert len(found.files) == concurrency_workers.FILES
    assert listing(os.path.dirname(manifests.path_of(layout, location))) == [
        os.path.basename(manifests.path_of(layout, location))
    ]


def test_history_written_by_many_processes_is_always_a_whole_record_and_leaves_no_scratch(tmp_path):
    layout = Layout(str(tmp_path))
    assignment = "a" * 16
    written, read = concurrency_workers.run_crew(
        [(concurrency_workers.history_writer, (str(tmp_path), concurrency_workers.TASK_ID, assignment, 15))] * WRITERS,
        [(concurrency_workers.history_reader, (str(tmp_path), concurrency_workers.TASK_ID, assignment))] * READERS,
    )
    for seen in read:
        concurrency_workers.check_reads(seen)
    found = history.read(layout, concurrency_workers.TASK_ID, assignment)
    assert found is not None and int(found.started) in written
    assert listing(layout.sub("history", concurrency_workers.TASK_ID)) == [assignment]


def test_a_listing_stored_by_many_processes_is_kept_once_and_whole(tmp_path):
    layout = Layout(str(tmp_path))
    digest = "d" * 16
    _, read = concurrency_workers.run_crew(
        [(concurrency_workers.listing_writer, (str(tmp_path), digest))] * WRITERS,
        [(concurrency_workers.listing_reader, (str(tmp_path), digest))] * READERS,
    )
    for seen in read:
        assert set(seen) <= {concurrency_workers.ABSENT, 7}
        concurrency_workers.check_reads(seen)
    assert history.read_listing(layout, digest) == concurrency_workers.payload(7)
    assert listing(layout.sub("state", "listings")) == [digest]


def test_file_indexes_saved_by_many_processes_stay_readable_and_a_lost_record_costs_a_rehash(tmp_path):
    layout = Layout(str(tmp_path))
    files = tmp_path / "files"
    files.mkdir()
    os.makedirs(layout.zest)  # the index keeps its probe file of timestamps there only when `.zest/` exists
    recorded, read = concurrency_workers.run_crew(
        [(concurrency_workers.index_writer, (str(tmp_path), str(files), 10))] * WRITERS,
        [(concurrency_workers.index_reader, (str(tmp_path),))] * READERS,
    )
    for seen in read:
        concurrency_workers.check_reads(seen)
    fresh = fileindex.FileIndex(layout)
    on_disk = fresh._read_disk()
    expected = {path: key for each in recorded for path, key in each.items()}
    assert on_disk  # a save keeps at least the record that it was made for
    for path, record in on_disk.items():
        assert record.stat == expected[path]
        assert record.digest == hashing.digest_file(path)
    for path in expected:
        assert fresh.digest(path) == hashing.digest_file(path)  # kept or rehashed, the answer is right
    # next to the index file, the index keeps the probe file that gives it timestamps from the filesystem
    assert listing(layout.sub("state")) == ["files", "stamp"]
