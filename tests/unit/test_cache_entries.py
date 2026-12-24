"""Entry format, storing, lookups, restores and the decision table (wiki Architecture §5, §6, J26)."""

import os
import shutil
import stat
from typing import Any

import pytest

from zest.core import decide, ir
from zest.state import atomic, entries, facts, logs, restore
from zest.state.layout import create_root


@pytest.fixture
def layout(tmp_path):
    return create_root(str(tmp_path / "project"))


def new_entry(layout, outputs=(), value=b"v", key="ab" * 32, **kw) -> entries.NewEntry:
    return entries.NewEntry(
        task="t",
        task_id="tid",
        key=key,
        values=(),
        result=b"r" * 32,
        duration=1.5,
        started=100.0,
        log="inv-1",
        listings=(),
        value=value,
        paths=("/p",),
        components={"code": b"c", "task": b"t"},
        outputs=outputs,
        **kw,
    )


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def source(tmp_path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def out_file(tmp_path, rel, data, mode=0o644) -> entries.OutFile:
    return entries.OutFile(
        rel,
        entries.FileKind.FILE,
        mode,
        len(data),
        b"d" * 32,
        None,
        source(tmp_path, "src-" + rel.replace("/", "_"), data),
    )


# entry format -----------------------------------------------------------------------------------------------


def test_a_small_entry_is_a_single_file_and_reads_back(layout, tmp_path):
    out = entries.OutLocation(str(tmp_path / "out"), (out_file(tmp_path, "a.txt", b"hello"),))
    stored = entries.store(layout, new_entry(layout, [out]))
    assert stored.published
    assert os.path.isfile(entries.entry_path(layout, "tid", "ab" * 32))
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None
    assert entry.value == b"v"
    assert entry.paths == ("/p",)
    assert entry.components == {"code": b"c", "task": b"t"}
    ((location, files),) = entry.outputs
    assert location == str(tmp_path / "out")
    assert files[0].rel == "a.txt"
    assert files[0].inline is not None
    start, length = files[0].inline
    assert entry.data[start : start + length] == b"hello"


def test_an_entry_with_a_large_file_is_a_directory(layout, tmp_path):
    data = b"x" * entries.LARGE
    out = entries.OutLocation(str(tmp_path / "out"), (out_file(tmp_path, "big.bin", data),))
    entries.store(layout, new_entry(layout, [out]))
    path = entries.entry_path(layout, "tid", "ab" * 32)
    assert os.path.isdir(path)
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None and entry.header.directory
    number = entry.outputs[0][1][0].large
    assert number is not None
    with open(entries.large_path(entry, number), "rb") as f:
        assert f.read() == data


def test_the_header_holds_what_lookups_need(layout):
    entries.store(layout, new_entry(layout))
    header = entries.read_header(layout, "tid", "ab" * 32)
    assert header is not None
    assert (header.task, header.key, header.result) == ("t", "ab" * 32, b"r" * 32)
    assert (header.duration, header.started, header.log) == (1.5, 100.0, "inv-1")
    assert header.size > 0


def test_a_lookup_for_a_missing_entry_is_none(layout):
    assert entries.read_header(layout, "tid", "00" * 32) is None
    assert entries.read(layout, "tid", "00" * 32) is None


def test_a_lookup_reads_only_the_header(layout, tmp_path):
    data = os.urandom(200_000)
    out = entries.OutLocation(str(tmp_path / "out"), (out_file(tmp_path, "a.bin", data),))
    entries.store(layout, new_entry(layout, [out]))
    path = entries.entry_path(layout, "tid", "ab" * 32)
    with open(path, "rb") as f:
        _, _, length = entries.PREFIX.unpack(f.read(entries.PREFIX.size))
    os.truncate(path, entries.PREFIX.size + length)
    header = entries.read_header(layout, "tid", "ab" * 32)
    assert header is not None and header.key == "ab" * 32
    assert entries.read(layout, "tid", "ab" * 32) is None


def test_the_size_of_an_entry_covers_the_blocks_it_occupies(layout, tmp_path):
    out = entries.OutLocation(str(tmp_path / "out"), (out_file(tmp_path, "a.bin", os.urandom(5000)),))
    entries.store(layout, new_entry(layout, [out]))
    header = entries.read_header(layout, "tid", "ab" * 32)
    assert header is not None
    assert header.size >= os.stat(entries.entry_path(layout, "tid", "ab" * 32)).st_blocks * 512


def test_a_file_that_changed_after_it_was_hashed_isnt_stored(layout, tmp_path):
    for size in (10, entries.LARGE):
        data = b"x" * size
        path = source(tmp_path, f"f{size}", data)
        seen = os.stat(path)
        file = entries.OutFile("", entries.FileKind.FILE, 0o644, size, b"d" * 32, None, path, "", None)
        file = file._replace(seen=(seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns, seen.st_ino, seen.st_dev))
        out = entries.OutLocation(str(tmp_path / "o"), (file,))
        assert entries.store(layout, new_entry(layout, [out], key=f"{size:064x}")).published
        with open(path, "ab") as f:
            f.write(b"more")
        with pytest.raises(entries.SourceChanged):
            entries.store(layout, new_entry(layout, [out], key=f"{size + 1:064x}"))
        assert os.listdir(layout.tmp) == []


def test_a_damaged_entry_is_a_miss(layout):
    entries.store(layout, new_entry(layout))
    with open(entries.entry_path(layout, "tid", "ab" * 32), "wb") as f:
        f.write(b"junk")
    assert entries.read_header(layout, "tid", "ab" * 32) is None
    assert entries.read(layout, "tid", "ab" * 32) is None


def test_the_first_entry_stored_for_a_key_wins(layout):
    assert entries.store(layout, new_entry(layout, value=b"first")).published
    assert not entries.store(layout, new_entry(layout, value=b"second")).published
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None and entry.value == b"first"


def test_a_replacing_store_overwrites_the_entry(layout):
    entries.store(layout, new_entry(layout, value=b"first"))
    assert entries.store(layout, new_entry(layout, value=b"second"), replace=True).published
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None and entry.value == b"second"


def test_a_replacing_store_can_change_between_a_file_and_a_directory(layout, tmp_path):
    entries.store(layout, new_entry(layout))
    big = out_file(tmp_path, "big", b"y" * entries.LARGE)
    entries.store(layout, new_entry(layout, [entries.OutLocation(str(tmp_path / "o"), (big,))]), replace=True)
    assert os.path.isdir(entries.entry_path(layout, "tid", "ab" * 32))
    entries.store(layout, new_entry(layout), replace=True)
    assert os.path.isfile(entries.entry_path(layout, "tid", "ab" * 32))


def _directory_entry(layout, tmp_path, value):
    big = out_file(tmp_path, "big", b"y" * entries.LARGE)
    return new_entry(layout, [entries.OutLocation(str(tmp_path / "o"), (big,))], value=value)


def test_a_replacing_store_goes_on_when_another_writer_moved_the_old_directory_entry_first(
    layout, tmp_path, monkeypatch
):
    entries.store(layout, _directory_entry(layout, tmp_path, b"old"))
    real = atomic.move_to_trash

    def rival_moves_it_first(trash, path):
        real(trash, path)
        return real(trash, path)  # the entry is gone now, as it is when another writer got to it first

    monkeypatch.setattr(atomic, "move_to_trash", rival_moves_it_first)
    assert entries.store(layout, _directory_entry(layout, tmp_path, b"new"), replace=True).published
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None and entry.value == b"new"
    assert os.listdir(layout.tmp) == []


def test_a_replacing_store_leaves_the_entry_of_a_writer_that_published_after_it_moved_the_old_one(
    layout, tmp_path, monkeypatch
):
    entries.store(layout, _directory_entry(layout, tmp_path, b"old"))
    real = atomic.move_to_trash
    final = entries.entry_path(layout, "tid", "ab" * 32)

    def rival_replaces_it(trash, path):
        real(trash, path)
        rival = os.path.join(layout.tmp, "rival")
        os.mkdir(rival)
        with open(os.path.join(rival, "content"), "wb") as f:
            f.write(b"rival")
        assert atomic.publish_dir(rival, final)
        raise FileNotFoundError(path)  # the old entry that this writer meant to move is gone

    monkeypatch.setattr(atomic, "move_to_trash", rival_replaces_it)
    stored = entries.store(layout, _directory_entry(layout, tmp_path, b"new"), replace=True)
    assert not stored.published
    with open(os.path.join(final, "content"), "rb") as f:
        assert f.read() == b"rival"
    assert os.listdir(layout.tmp) == []


def test_publishing_leaves_nothing_in_tmp(layout, tmp_path):
    entries.store(layout, new_entry(layout))
    entries.store(layout, new_entry(layout))
    assert os.listdir(layout.tmp) == []


def test_a_value_of_none_reads_back_as_none(layout):
    entries.store(layout, new_entry(layout, value=None))
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None and entry.value is None


def test_touching_an_entry_sets_its_modification_time(layout):
    entries.store(layout, new_entry(layout))
    path = entries.entry_path(layout, "tid", "ab" * 32)
    os.utime(path, (1000, 1000))
    entries.touch(layout, "tid", "ab" * 32)
    assert os.stat(path).st_mtime > 1_000_000


# restores ---------------------------------------------------------------------------------------------------


def stored_entry(layout, tmp_path, files):
    location = str(tmp_path / "out")
    entries.store(layout, new_entry(layout, [entries.OutLocation(location, tuple(files))]))
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None
    return location, entry


def test_a_restore_keeps_permissions_symlinks_and_empty_directories(layout, tmp_path):
    files = [
        entries.OutFile("", entries.FileKind.DIR, 0o755),
        out_file(tmp_path, "run.sh", b"#!/bin/sh\n", 0o755),
        out_file(tmp_path, "sub/data.txt", b"data", 0o600),
        entries.OutFile("sub", entries.FileKind.DIR, 0o755),
        entries.OutFile("empty", entries.FileKind.DIR, 0o700),
        entries.OutFile("link", entries.FileKind.LINK, 0o777, target="run.sh"),
    ]
    location, entry = stored_entry(layout, tmp_path, files)
    restore.restore(layout, entry, "run-1", "tid/" + "ab" * 32, {})
    assert stat.S_IMODE(os.stat(f"{location}/run.sh").st_mode) == 0o755
    assert stat.S_IMODE(os.stat(f"{location}/sub/data.txt").st_mode) == 0o600
    assert read_bytes(f"{location}/sub/data.txt") == b"data"
    assert os.path.isdir(f"{location}/empty") and os.listdir(f"{location}/empty") == []
    assert stat.S_IMODE(os.stat(f"{location}/empty").st_mode) == 0o700
    assert os.readlink(f"{location}/link") == "run.sh"


def test_a_restore_of_a_large_file_reproduces_it(layout, tmp_path):
    data = os.urandom(entries.LARGE + 5)
    location, entry = stored_entry(
        layout, tmp_path, [entries.OutFile("", entries.FileKind.DIR, 0o755), out_file(tmp_path, "big.bin", data)]
    )
    restore.restore(layout, entry, "run-1", "tid/" + "ab" * 32, {})
    assert read_bytes(f"{location}/big.bin") == data


def test_a_restored_large_file_is_a_copy_that_never_shares_the_cached_file(layout, tmp_path):
    data = os.urandom(entries.LARGE + 5)
    location, entry = stored_entry(
        layout, tmp_path, [entries.OutFile("", entries.FileKind.DIR, 0o755), out_file(tmp_path, "big.bin", data)]
    )
    number = entry.outputs[0][1][1].large
    assert number is not None
    cached = entries.large_path(entry, number)
    restore.restore(layout, entry, "run-1", "tid/" + "ab" * 32, {})
    assert os.stat(f"{location}/big.bin").st_ino != os.stat(cached).st_ino
    with open(f"{location}/big.bin", "ab") as f:
        f.write(b"appended")
    assert read_bytes(cached) == data


def test_a_restore_of_an_entry_replaced_meanwhile_raises_entry_gone(layout, tmp_path):
    _location, entry = stored_entry(
        layout,
        tmp_path,
        [entries.OutFile("", entries.FileKind.DIR, 0o755), out_file(tmp_path, "big", b"z" * entries.LARGE)],
    )
    other = out_file(tmp_path, "big", b"y" * entries.LARGE)
    replacement = new_entry(layout, [entries.OutLocation(str(tmp_path / "out"), (other,))], value=b"other")
    entries.store(layout, replacement._replace(started=999.0), replace=True)
    with pytest.raises(entries.EntryGone):
        restore.restore(layout, entry, "run-1", "tid/" + "ab" * 32, {})


def test_a_restore_stops_at_a_foreign_file_and_leaves_it(layout, tmp_path):
    location, entry = stored_entry(
        layout, tmp_path, [entries.OutFile("", entries.FileKind.DIR, 0o755), out_file(tmp_path, "a.txt", b"new")]
    )
    os.makedirs(location)
    with open(f"{location}/mine.txt", "w") as f:
        f.write("keep me")
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", "tid/" + "ab" * 32, {})
    assert stop.value.paths == [f"{location}/mine.txt"]
    assert read_bytes(f"{location}/mine.txt") == b"keep me"
    assert not os.path.exists(f"{location}/a.txt")


def test_a_restore_of_a_vanished_entry_raises_entry_gone(layout, tmp_path):
    _location, entry = stored_entry(
        layout,
        tmp_path,
        [entries.OutFile("", entries.FileKind.DIR, 0o755), out_file(tmp_path, "big", b"z" * entries.LARGE)],
    )
    shutil.rmtree(entry.path)
    with pytest.raises(entries.EntryGone):
        restore.restore(layout, entry, "run-1", "tid/" + "ab" * 32, {})


# stored logs ------------------------------------------------------------------------------------------------


def test_a_stored_log_reads_back_and_is_compressed(layout, tmp_path):
    live = str(tmp_path / "live")
    writer = logs.LogWriter(live)
    writer.write(logs.LogKind.STDOUT, b"hello " * 1000)
    writer.write(logs.LogKind.WARNING, b"careful")
    writer.close()
    assert logs.store(layout, live, "inv-1")
    assert os.path.getsize(logs.stored_path(layout, "inv-1")) < os.path.getsize(live)
    records = logs.read_stored(layout, "inv-1")
    assert records is not None
    assert [r.kind for r in records] == [logs.LogKind.STDOUT, logs.LogKind.WARNING]
    assert records[1].data == b"careful"


def test_a_missing_log_isnt_stored(layout, tmp_path):
    assert not logs.store(layout, str(tmp_path / "nothing"), "x")
    assert logs.read_stored(layout, "x") is None


def test_an_empty_log_is_stored_and_reads_back_empty(layout, tmp_path):
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    assert logs.store(layout, str(empty), "x")
    assert logs.read_stored(layout, "x") == []


# the decision table -----------------------------------------------------------------------------------------

CACHED = ir.Flag.CACHED
HOLD, MISS = decide.LocationState.HOLDS, decide.LocationState.MISSING


def decision(**kw) -> decide.Decision:
    base: dict[str, Any] = {"flags": CACHED, "key": b"k", "entry": object(), "locations": (HOLD,)}
    base.update(kw)
    return decide.action_for(decide.RunFacts(**base))


def test_a_source_is_evaluated():
    assert decide.action_for(decide.RunFacts(kind=ir.Kind.SOURCE)).action == decide.Action.EVALUATE


def test_a_cached_task_with_an_entry_and_its_outputs_in_place_is_up_to_date():
    assert decision() == decide.Decision(decide.Action.UP_TO_DATE, decide.Reason.UP_TO_DATE)


def test_a_cached_task_with_an_entry_and_outputs_not_in_place_is_restored():
    for state in (decide.LocationState.MISSING, decide.LocationState.OTHER, decide.LocationState.BEING_WRITTEN):
        assert decision(locations=(HOLD, state)) == decide.Decision(decide.Action.RESTORE, decide.Reason.RESTORE)


def test_a_hash_clash_at_lookup_is_a_miss(layout):
    values = (("out", (("w", "int", "8"),)),)
    entries.store(layout, new_entry(layout)._replace(values=values))
    key = "ab" * 32
    assert facts.lookup_entry(layout, "tid", "t", key, values) is not None
    assert facts.lookup_entry(layout, "tid", "t", key, (("out", (("w", "int", "9"),)),)) is None
    assert facts.lookup_entry(layout, "tid", "other", key, values) is None


def test_a_cached_task_with_no_entry_runs():
    assert decision(entry=None) == decide.Decision(decide.Action.RUN, decide.Reason.NO_ENTRY)
    assert decide.action_for(decide.RunFacts(flags=CACHED, key=b"k", entry=None)).reason == decide.Reason.NO_ENTRY


def test_a_task_with_nothing_to_place_and_an_entry_is_up_to_date():
    assert decision(locations=()) == decide.Decision(decide.Action.UP_TO_DATE, decide.Reason.UP_TO_DATE)


def test_a_task_with_no_key_runs_even_with_an_entry():
    assert decision(key=None) == decide.Decision(decide.Action.RUN, decide.Reason.NO_ENTRY)


def test_rerun_always_and_uncached_tasks_run_even_with_an_entry():
    rerun = decide.action_for(decide.RunFacts(flags=CACHED, key=b"k", entry=object(), rerun=True))
    assert (rerun.action, rerun.reason) == (decide.Action.RUN, decide.Reason.RERUN)
    assert decision(flags=CACHED | ir.Flag.ALWAYS) == decide.Decision(decide.Action.RUN, decide.Reason.ALWAYS)
    assert decision(flags=0) == decide.Decision(decide.Action.RUN, decide.Reason.NOT_CACHED)


def test_a_task_with_pending_inputs_is_unknown():
    result = decide.action_for(decide.RunFacts(flags=CACHED, pending="r1"))
    assert result == decide.Decision(decide.Action.UNKNOWN, decide.Reason.PENDING, ("r1",))


def test_a_modifies_task_is_decided_from_its_recorded_states():
    state = decide.ModifiesState((("/p/a", "d1"),))
    result = decide.action_for(decide.RunFacts(flags=CACHED, key=b"k", modifies=state))
    assert result == decide.Decision(decide.Action.RUN, decide.Reason.NEW_CONTENT, ())


def test_a_modifies_task_with_a_pending_input_is_unknown():
    facts_ = decide.RunFacts(flags=CACHED, modifies=decide.ModifiesState(()), pending="r1")
    assert decide.action_for(facts_) == decide.Decision(decide.Action.UNKNOWN, decide.Reason.PENDING, ("r1",))


def test_each_rule_wins_over_the_next_when_both_apply():
    both = [
        (decide.RunFacts(kind=ir.Kind.SOURCE, flags=ir.Flag.INTERACTIVE), decide.Reason.SOURCE),
        (decide.RunFacts(flags=ir.Flag.INTERACTIVE, downstream_of_interactive=True), decide.Reason.INTERACTIVE),
        (decide.RunFacts(downstream_of_interactive=True, rerun=True), decide.Reason.DOWNSTREAM_OF_INTERACTIVE),
        (decide.RunFacts(rerun=True, flags=ir.Flag.ALWAYS), decide.Reason.RERUN),
        (decide.RunFacts(flags=ir.Flag.ALWAYS), decide.Reason.ALWAYS),
        (decide.RunFacts(flags=ir.Flag(0), modifies=decide.ModifiesState(())), decide.Reason.NOT_CACHED),
        (decide.RunFacts(flags=CACHED, modifies=decide.ModifiesState(()), pending="r1"), decide.Reason.PENDING),
        (decide.RunFacts(flags=CACHED, pending="r1", key=None), decide.Reason.PENDING),
        (decide.RunFacts(flags=CACHED, key=None, locations=(HOLD,)), decide.Reason.NO_ENTRY),
        (decide.RunFacts(flags=CACHED, key=b"k", entry=object(), locations=(HOLD,)), decide.Reason.UP_TO_DATE),
    ]
    for run_facts, reason in both:
        assert decide.action_for(run_facts).reason == reason
