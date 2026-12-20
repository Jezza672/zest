"""The `@modifies` records, the entries that hold their files, and putting recorded files back (J29)."""

import os

import pytest

from zest.state import entries, modifies, restore
from zest.state.fileindex import FileIndex
from zest.state.layout import create_root

TASK = "tid"
KEY = "ab" * 32


@pytest.fixture
def layout(tmp_path):
    return create_root(str(tmp_path / "project"))


@pytest.fixture
def files(tmp_path):
    root = tmp_path / "project" / "rtl"
    root.mkdir(parents=True)
    return root


def write(path, text):
    path.write_text(text)
    return str(path)


def take(layout, *paths):
    return modifies.snapshot(FileIndex(layout), paths)


def test_a_state_is_the_digests_of_its_files_in_path_order(layout, files):
    b, a = write(files / "b.sv", "b"), write(files / "a.sv", "a")
    state = take(layout, b, a)
    assert [f.path for f in state.files] == [a, b]
    assert [path for path, _ in modifies.listing(state)] == [a, b]


def test_equal_content_gives_equal_digests_and_other_content_another(layout, files):
    a = write(files / "a.sv", "one")
    first = take(layout, a)
    assert take(layout, a).digest == first.digest
    write(files / "a.sv", "two")
    assert take(layout, a).digest != first.digest


def test_a_file_that_isnt_there_is_left_out_of_the_state(layout, files):
    a = write(files / "a.sv", "x")
    assert take(layout, a, str(files / "gone.sv")).files == take(layout, a).files


def test_the_empty_state_has_a_digest(layout, files):
    empty = take(layout).digest
    assert len(empty) == 64
    assert int(empty, 16) >= 0
    assert empty == take(layout).digest
    assert empty != take(layout, write(files / "a.sv", "x")).digest


def test_the_state_key_depends_on_the_run_key_and_the_state():
    assert modifies.state_key(KEY, "s1") != modifies.state_key(KEY, "s2")
    assert modifies.state_key(KEY, "s1") != modifies.state_key("cd" * 32, "s1")


def test_a_record_is_read_back_with_both_listings(layout, files):
    a = write(files / "a.sv", "old")
    before = take(layout, a)
    write(files / "a.sv", "new")
    after = take(layout, a)
    assert modifies.record(layout, TASK, KEY, before, after, b"res")
    [found] = modifies.read_records(layout, TASK, KEY)
    assert found.id == before.digest
    assert found.before == modifies.listing(before)
    assert found.after == modifies.listing(after)
    assert found.after_digest == after.digest
    assert found.result == b"res"


def test_the_first_record_for_a_before_state_stays(layout, files):
    a = write(files / "a.sv", "old")
    before = take(layout, a)
    write(files / "a.sv", "new")
    first = take(layout, a)
    write(files / "a.sv", "newer")
    second = take(layout, a)
    assert modifies.record(layout, TASK, KEY, before, first, b"1")
    assert not modifies.record(layout, TASK, KEY, before, second, b"2")
    [found] = modifies.read_records(layout, TASK, KEY)
    assert found.after_digest == first.digest


def test_records_of_other_keys_are_not_read(layout, files):
    a = write(files / "a.sv", "x")
    state = take(layout, a)
    modifies.record(layout, TASK, KEY, state, state, b"")
    assert modifies.read_records(layout, TASK, "cd" * 32) == []
    assert modifies.read_records(layout, "other", KEY) == []


def test_a_record_without_its_listing_isnt_returned(layout, files):
    a = write(files / "a.sv", "x")
    state = take(layout, a)
    modifies.record(layout, TASK, KEY, state, state, b"")
    os.unlink(layout.sub("modifies", TASK, KEY, "states", state.digest))
    assert modifies.read_records(layout, TASK, KEY) == []


def test_a_record_that_lacks_a_field_raises(layout, files):
    a = write(files / "a.sv", "x")
    state = take(layout, a)
    modifies.record(layout, TASK, KEY, state, state, b"")
    path = layout.sub("modifies", TASK, KEY, "records", state.digest)
    with open(path, "w") as f:
        f.write('{"format": 1, "before": "x"}')
    with pytest.raises(KeyError):
        modifies.read_records(layout, TASK, KEY)


def test_a_record_of_another_format_is_no_record(layout, files):
    a = write(files / "a.sv", "x")
    state = take(layout, a)
    modifies.record(layout, TASK, KEY, state, state, b"")
    with open(layout.sub("modifies", TASK, KEY, "records", state.digest), "w") as f:
        f.write('{"format": 99}')
    assert modifies.read_records(layout, TASK, KEY) == []


def put_back(entry, current, target, index, copy_stored, force=False):
    modifies.check_put_back(entry, current, target, index, copy_stored, force)
    modifies.put_back(entry, current, target, index)


def store(layout, state, key=None):
    new = entries.NewEntry(
        task="t",
        task_id=TASK,
        key=key or modifies.state_key(KEY, state.digest),
        values=(),
        result=b"r",
        duration=0.0,
        started=0.0,
        log=None,
        listings=(),
        value=None,
        paths=(),
        components={},
        outputs=modifies.locations(state),
    )
    assert entries.store(layout, new).published


def read_entry(layout, state):
    entry = entries.read(layout, TASK, modifies.state_key(KEY, state.digest))
    assert entry is not None
    return entry


def test_the_entry_of_a_state_is_found_by_its_digest(layout, files):
    state = take(layout, write(files / "a.sv", "x"))
    assert not modifies.is_stored(layout, TASK, KEY, state.digest)
    store(layout, state)
    assert modifies.is_stored(layout, TASK, KEY, state.digest)


def test_records_outlive_the_entries_they_refer_to(layout, files):
    a = write(files / "a.sv", "x")
    state = take(layout, a)
    store(layout, state)
    modifies.record(layout, TASK, KEY, state, state, b"")
    os.unlink(entries.entry_path(layout, TASK, modifies.state_key(KEY, state.digest)))
    assert len(modifies.read_records(layout, TASK, KEY)) == 1


def test_put_back_replaces_only_the_files_that_differ(layout, files):
    a, b = write(files / "a.sv", "a-old"), write(files / "b.sv", "b-old")
    before = take(layout, a, b)
    write(files / "a.sv", "a-new")
    write(files / "b.sv", "b-new")
    after = take(layout, a, b)
    store(layout, after)
    write(files / "a.sv", "a-old")  # reverted; b still has the new content
    index = FileIndex(layout)
    entry = read_entry(layout, after)
    current = {a: dict(modifies.listing(before))[a], b: dict(modifies.listing(after))[b]}
    seen = os.stat(b)
    put_back(entry, current, dict(modifies.listing(after)), index, copy_stored=True)
    assert (os.stat(b).st_ino, os.stat(b).st_mtime_ns) == (seen.st_ino, seen.st_mtime_ns)
    assert (files / "a.sv").read_text() == "a-new"
    assert (files / "b.sv").read_text() == "b-new"


def test_put_back_removes_a_file_the_target_state_lacks(layout, files):
    a, b = write(files / "a.sv", "a"), write(files / "b.sv", "b")
    full = take(layout, a, b)
    only_a = take(layout, a)
    store(layout, only_a)
    entry = read_entry(layout, only_a)
    put_back(entry, dict(modifies.listing(full)), dict(modifies.listing(only_a)), FileIndex(layout), True)
    assert not (files / "b.sv").exists()
    assert (files / "a.sv").read_text() == "a"


def test_put_back_creates_a_file_that_is_missing(layout, files):
    a = write(files / "a.sv", "a")
    state = take(layout, a)
    store(layout, state)
    os.unlink(a)
    entry = read_entry(layout, state)
    put_back(entry, {}, dict(modifies.listing(state)), FileIndex(layout), copy_stored=False)
    assert (files / "a.sv").read_text() == "a"


def test_put_back_stops_when_a_file_was_edited_since_it_was_read(layout, files):
    a = write(files / "a.sv", "old")
    before = take(layout, a)
    write(files / "a.sv", "new")
    after = take(layout, a)
    store(layout, after)
    write(files / "a.sv", "my edit")
    entry = read_entry(layout, after)
    with pytest.raises(restore.RestoreBlocked) as stopped:
        put_back(entry, dict(modifies.listing(before)), dict(modifies.listing(after)), FileIndex(layout), True)
    assert stopped.value.paths == [a]
    assert (files / "a.sv").read_text() == "my edit"


def test_put_back_stops_when_the_replaced_content_isnt_stored(layout, files):
    a = write(files / "a.sv", "old")
    before = take(layout, a)
    write(files / "a.sv", "new")
    after = take(layout, a)
    store(layout, after)
    write(files / "a.sv", "old")
    entry = read_entry(layout, after)
    current, target = dict(modifies.listing(before)), dict(modifies.listing(after))
    with pytest.raises(restore.RestoreBlocked):
        put_back(entry, current, target, FileIndex(layout), copy_stored=False)
    assert (files / "a.sv").read_text() == "old"
    put_back(entry, current, target, FileIndex(layout), copy_stored=False, force=True)
    assert (files / "a.sv").read_text() == "new"


def test_the_key_of_a_run_differs_from_the_key_of_its_before_state_even_when_nothing_changed(layout, files):
    state = take(layout, write(files / "a.sv", "x"))
    assert modifies.run_key(KEY, state.digest, state.digest) != modifies.state_key(KEY, state.digest)


def test_the_entry_of_a_state_isnt_the_entry_of_a_run(layout, files):
    state = take(layout, write(files / "a.sv", "x"))
    store(layout, state)
    assert modifies.is_stored(layout, TASK, KEY, state.digest)
    assert not modifies.run_stored(layout, TASK, KEY, state.digest, state.digest)
    store(layout, state, modifies.run_key(KEY, state.digest, state.digest))
    assert modifies.run_stored(layout, TASK, KEY, state.digest, state.digest)


def test_the_key_of_a_run_depends_on_both_states():
    assert modifies.run_key(KEY, "a", "b") != modifies.run_key(KEY, "b", "a")
    assert modifies.run_key(KEY, "a", "b") != modifies.run_key(KEY, "a", "c")


def test_put_back_changes_nothing_when_the_entry_lacks_a_file_it_needs(layout, files):
    a, b = write(files / "a.sv", "a-old"), write(files / "b.sv", "b-old")
    before = take(layout, a, b)
    write(files / "a.sv", "a-new")
    write(files / "b.sv", "b-new")
    after = take(layout, a, b)
    only_a = take(layout, a)
    store(layout, only_a)  # holds a.sv but not b.sv
    write(files / "a.sv", "a-old")
    write(files / "b.sv", "b-old")
    entry = read_entry(layout, only_a)
    with pytest.raises(entries.EntryGone):
        put_back(entry, dict(modifies.listing(before)), dict(modifies.listing(after)), FileIndex(layout), True)
    assert (files / "a.sv").read_text() == "a-old"
    assert (files / "b.sv").read_text() == "b-old"
