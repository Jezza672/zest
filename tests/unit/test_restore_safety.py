"""The restore rule, `local=` outputs and hash-clash judgement (wiki Architecture §6, J25, J36)."""

import hashlib
import os
from pathlib import Path

import pytest

from zest.core import decide
from zest.state import entries, facts, hashing, manifests, restore
from zest.state.layout import create_root

NAME = "tid/" + "ab" * 32


@pytest.fixture
def layout(tmp_path):
    return create_root(str(tmp_path / "project"))


def stored(layout, tmp_path, location, files, key="ab" * 32):
    """Store an entry holding `files`, a mapping from a relative path to content, in `location`; return it as read."""
    out = [entries.OutFile("", entries.FileKind.DIR, 0o755)]
    for rel, data in files.items():
        src = tmp_path / ("src-" + rel.replace("/", "_"))
        src.write_bytes(data)
        out.append(entries.OutFile(rel, entries.FileKind.FILE, 0o644, len(data), b"d" * 32, None, str(src)))
    new = entries.NewEntry(
        "t",
        "tid",
        key,
        (),
        b"r" * 32,
        1.0,
        100.0,
        None,
        (),
        b"v",
        (),
        {"code": b"c"},
        [entries.OutLocation(location, tuple(out))],
    )
    entries.store(layout, new)
    entry = entries.read(layout, "tid", key)
    assert entry is not None
    return entry


def put(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_text(text)


def written_by_zest(layout, location):
    """Record `location` as complete, as a run that wrote what is there would."""
    return manifests.finish(layout, location, "run-0", "z:t")


def test_a_missing_file_is_restored(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    restore.restore(layout, entry, "run-1", NAME, {})
    assert Path(out, "a.txt").read_text() == "A"


def test_a_file_the_manifest_shows_zest_wrote_is_replaced(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(f"{out}/a.txt", "older")
    put(f"{out}/gone.txt", "also zest's")
    written_by_zest(layout, out)
    assert restore.blocked(layout, entry) == []
    restore.restore(layout, entry, "run-1", NAME, {})
    assert Path(out, "a.txt").read_text() == "A"
    assert not os.path.exists(f"{out}/gone.txt")
    assert not os.path.exists(layout.sub("rescued")) or not any(Path(layout.sub("rescued")).rglob("*"))


def test_an_edited_file_stops_the_restore_and_is_named(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(f"{out}/a.txt", "zest's")
    written_by_zest(layout, out)
    put(f"{out}/a.txt", "my edit, which is longer")
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [f"{out}/a.txt"]
    assert Path(out, "a.txt").read_text() == "my edit, which is longer"


def test_a_file_in_a_location_with_no_manifest_stops_the_restore(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(f"{out}/notes.txt", "mine")
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [f"{out}/notes.txt"]
    assert Path(out, "notes.txt").read_text() == "mine"


def test_a_location_whose_manifest_says_being_written_accounts_for_nothing(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(f"{out}/a.txt", "half written")
    manifests.begin(layout, out, "run-0", "z:t")
    assert restore.blocked(layout, entry) == [f"{out}/a.txt"]


def test_a_symbolic_link_zest_didnt_write_stops_the_restore(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    os.makedirs(out)
    os.symlink("elsewhere", f"{out}/link")
    assert restore.blocked(layout, entry) == [f"{out}/link"]


def test_a_file_where_the_location_should_be_a_directory_stops_the_restore(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(out, "a file of mine")
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [out]
    assert Path(out).read_text() == "a file of mine"


def test_nothing_is_changed_when_a_restore_stops(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A", "b.txt": b"B"})
    put(f"{out}/a.txt", "zest's")
    put(f"{out}/other.txt", "zest's too")
    written_by_zest(layout, out)
    before = manifests.read(layout, out)
    put(f"{out}/b.txt", "mine")
    with pytest.raises(restore.RestoreBlocked):
        restore.restore(layout, entry, "run-1", NAME, {})
    assert Path(out, "a.txt").read_text() == "zest's"
    assert Path(out, "other.txt").read_text() == "zest's too"
    assert manifests.read(layout, out) == before


def test_force_replaces_and_removes_files_zest_has_no_copy_of(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(f"{out}/a.txt", "mine")
    put(f"{out}/notes.txt", "mine too")
    restore.restore(layout, entry, "run-1", NAME, {}, force=True)
    assert Path(out, "a.txt").read_text() == "A"
    assert not os.path.exists(f"{out}/notes.txt")


def test_force_replaces_a_file_where_a_directory_belongs(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(out, "a file of mine")
    restore.restore(layout, entry, "run-1", NAME, {}, force=True)
    assert Path(out, "a.txt").read_text() == "A"


def test_a_restore_writes_a_complete_manifest_naming_the_entry(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    behind = (("seed", "int", "1"),)
    restore.restore(layout, entry, "run-1", NAME, {out: behind})
    manifest = manifests.read(layout, out)
    assert manifest is not None
    assert (manifest.state, manifest.entry, manifest.run, manifest.values) == (
        manifests.ManifestState.WRITTEN,
        NAME,
        "run-1",
        behind,
    )
    assert facts.location_state(layout, out, NAME, True) == facts.LocationState.HOLDS


# `local=` outputs -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel", "patterns", "expected"),
    [
        ("waves/big.vcd", ["waves/**"], True),
        ("waves/deep/big.vcd", ["waves/**"], True),
        ("report.txt", ["waves/**"], False),
        ("wavesX/big.vcd", ["waves/**"], False),
        ("a/b/c.vcd", ["**/*.vcd"], True),
        ("c.vcd", ["**/*.vcd"], True),
        ("c.txt", ["**/*.vcd"], False),
        ("waves/x.vcd", ["*.vcd"], False),
        ("x.vcd", ["*.vcd", "other"], True),
        ("x.vcd", [], False),
    ],
)
def test_local_patterns_match_paths_below_the_output_directory(rel, patterns, expected):
    assert entries.is_local(rel, patterns) is expected


def local_entry(layout, tmp_path, location, digest=b"w" * 32):
    big = tmp_path / "big.vcd"
    big.write_bytes(b"W" * 5000)
    small = tmp_path / "report.txt"
    small.write_bytes(b"passed")
    files = (
        entries.OutFile("", entries.FileKind.DIR, 0o755),
        entries.OutFile("waves", entries.FileKind.DIR, 0o755),
        entries.OutFile("waves/big.vcd", entries.FileKind.FILE, 0o644, 5000, digest, None, str(big), local=True),
        entries.OutFile("report.txt", entries.FileKind.FILE, 0o644, 6, b"r" * 32, None, str(small)),
    )
    new = entries.NewEntry(
        "t", "tid", "cd" * 32, (), b"r" * 32, 1.0, 100.0, None, (), b"v", (), {}, [entries.OutLocation(location, files)]
    )
    stored_ = entries.store(layout, new)
    entry = entries.read(layout, "tid", "cd" * 32)
    assert entry is not None
    return entry, stored_


def test_a_local_file_is_recorded_by_digest_and_not_stored(layout, tmp_path):
    entry, stored_ = local_entry(layout, tmp_path, str(tmp_path / "out"))
    assert stored_.size < 5000
    by_rel = {f.rel: f for f in entry.outputs[0][1]}
    assert by_rel["waves/big.vcd"].local and by_rel["waves/big.vcd"].digest == b"w" * 32
    assert by_rel["waves/big.vcd"].inline is None and by_rel["waves/big.vcd"].large is None
    assert not by_rel["report.txt"].local
    assert [p for p, _ in entries.local_files(entry)] == [str(tmp_path / "out" / "waves" / "big.vcd")]


def test_local_files_are_intact_when_their_content_has_the_recorded_digest(layout, tmp_path):
    content = b"W" * 5000
    out = tmp_path / "out"
    entry, _ = local_entry(layout, tmp_path, str(out), hashlib.sha256(content).digest())
    path = out / "waves" / "big.vcd"
    assert not restore.local_intact(entry)  # missing
    put(str(path), "W" * 4999 + "X")
    assert not restore.local_intact(entry)  # edited, with the same length
    path.write_bytes(content)
    assert restore.local_intact(entry)


def test_a_local_file_that_is_a_link_is_not_intact(layout, tmp_path):
    content = b"W" * 5000
    out = tmp_path / "out"
    entry, _ = local_entry(layout, tmp_path, str(out), hashlib.sha256(content).digest())
    target = tmp_path / "elsewhere.vcd"
    target.write_bytes(content)
    (out / "waves").mkdir(parents=True)
    os.symlink(target, out / "waves" / "big.vcd")
    assert not restore.local_intact(entry)


def test_a_restore_leaves_local_files_in_place_and_writes_the_rest(layout, tmp_path):
    out = tmp_path / "out"
    entry, _ = local_entry(layout, tmp_path, str(out))
    put(str(out / "waves" / "big.vcd"), "kept")
    put(str(out / "report.txt"), "zest's old report")
    written_by_zest(layout, str(out))
    restore.restore(layout, entry, "run-1", NAME, {})
    assert (out / "waves" / "big.vcd").read_text() == "kept"
    assert (out / "report.txt").read_text() == "passed"


def test_an_unknown_file_beside_local_files_still_stops_the_restore(layout, tmp_path):
    out = tmp_path / "out"
    entry, _ = local_entry(layout, tmp_path, str(out))
    put(str(out / "waves" / "big.vcd"), "kept")
    put(str(out / "mine.txt"), "mine")
    assert restore.blocked(layout, entry) == [str(out / "mine.txt")]


# hash clashes ---------------------------------------------------------------------------------------------


def test_a_manifest_clashes_with_other_values_behind_the_same_location(layout, tmp_path):
    out = str(tmp_path / "out")
    manifest = manifests.finish(layout, out, "r", "z:t", (("seed", "int", "1"), ("top", "str", "alu")))
    assert not manifests.clashes(manifest, (("top", "str", "alu"), ("seed", "int", "1")))
    assert manifests.clashes(manifest, (("seed", "int", "2"), ("top", "str", "alu")))
    assert manifests.clashes(manifest, (("seed", "str", "1"), ("top", "str", "alu")))
    assert manifests.clashes(manifest, (("seed", "int", "1"),))


def test_values_the_location_doesnt_depend_on_are_not_judged(layout, tmp_path):
    from zest.core import locations
    from zest.core.encoding import encode

    a = {"seed": encode(1), "config": encode("a")}
    b = {"seed": encode(1), "config": encode("b")}
    template = ".build/seed_{seed}/"
    behind = lambda assignment: tuple(
        (n, e.tag, e.text)
        for n, e in assignment.items()
        if n in locations.values_behind(template, assignment, ["seed", "config"])
    )
    out = str(tmp_path / "out")
    manifest = manifests.finish(layout, out, "r", "z:t", behind(a))
    assert not manifests.clashes(manifest, behind(b))
    with_hash = lambda assignment: tuple(
        (n, e.tag, e.text)
        for n, e in assignment.items()
        if n in locations.values_behind("{hash}/", assignment, ["seed", "config"])
    )
    assert manifests.clashes(manifests.finish(layout, out, "r", "z:t", with_hash(a)), with_hash(b))


def test_a_location_with_no_manifest_or_no_recorded_values_doesnt_clash(layout, tmp_path):
    out = str(tmp_path / "out")
    assert not manifests.clashes(None, (("seed", "int", "1"),))
    assert not manifests.clashes(manifests.finish(layout, out, "r", "z:t"), (("seed", "int", "1"),))


# up to date -----------------------------------------------------------------------------------------------


def test_a_location_being_written_is_never_up_to_date(layout, tmp_path):
    out = str(tmp_path / "out")
    os.makedirs(out)
    manifests.begin(layout, out, "r", "z:t")
    for check_files in (False, True):
        assert facts.location_state(layout, out, NAME, check_files) == facts.LocationState.BEING_WRITTEN
    state = facts.location_state(layout, out, NAME, False)
    action = decide.action_for(decide_facts([state])).action
    assert action == decide.Action.RESTORE


def decide_facts(states):
    from zest.core.ir import Flag, Kind

    return decide.RunFacts(kind=Kind.TASK, flags=Flag.CACHED, key=b"k", entry=object(), locations=tuple(states))


def test_planning_reads_the_manifest_alone_and_execution_compares_every_file(layout, tmp_path):
    out = str(tmp_path / "out")
    put(f"{out}/a.txt", "x")
    manifests.finish(layout, out, "r", "z:t", entry=NAME)
    put(f"{out}/extra.txt", "x")
    assert facts.location_state(layout, out, NAME, False) == facts.LocationState.HOLDS
    assert facts.location_state(layout, out, NAME, True) == facts.LocationState.OTHER
    assert facts.location_state(layout, out, "other/entry", False) == facts.LocationState.OTHER


# a file edited, or an entry lost, while a restore is under way ------------------------------------------------


def stored_in_two(layout, tmp_path, first, second):
    """Store an entry with the file `a.txt` in the directory `first` and the file `second` as a location of its own."""
    (tmp_path / "src-a").write_bytes(b"A")
    (tmp_path / "src-c").write_bytes(b"C")
    new = entries.NewEntry(
        "t", "tid", "ef" * 32, (), b"r" * 32, 1.0, 100.0, None, (), b"v", (), {},
        [
            entries.OutLocation(
                first,
                (entries.OutFile("", entries.FileKind.DIR, 0o755), entries.OutFile("a.txt", entries.FileKind.FILE, 0o644, 1, b"a" * 32, None, str(tmp_path / "src-a"))),
            ),
            entries.OutLocation(second, (entries.OutFile("", entries.FileKind.FILE, 0o644, 1, b"c" * 32, None, str(tmp_path / "src-c")),)),
        ],
    )  # fmt: skip
    entries.store(layout, new)
    entry = entries.read(layout, "tid", "ef" * 32)
    assert entry is not None
    return entry


def test_an_edited_created_file_stops_the_restore_before_the_directory_is_changed(layout, tmp_path):
    out = str(tmp_path / "out")
    made = str(tmp_path / "made.txt")
    entry = stored_in_two(layout, tmp_path, out, made)
    put(f"{out}/a.txt", "zest's old")
    put(made, "zest's old")
    written_by_zest(layout, out)
    written_by_zest(layout, made)
    before = manifests.read(layout, out)
    put(made, "my own edit")
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [made]
    assert Path(out, "a.txt").read_text() == "zest's old"
    assert manifests.read(layout, out) == before
    assert Path(made).read_text() == "my own edit"


def test_a_file_edited_after_the_first_check_is_not_deleted(layout, tmp_path, monkeypatch):
    out = str(tmp_path / "out")
    made = str(tmp_path / "made.txt")
    entry = stored_in_two(layout, tmp_path, out, made)
    put(f"{out}/a.txt", "zest's old")
    put(made, "zest's old")
    written_by_zest(layout, out)
    written_by_zest(layout, made)
    real = restore._write

    def write_then_edit(*args):
        real(*args)
        put(made, "an edit saved while the restore ran")

    monkeypatch.setattr(restore, "_write", write_then_edit)
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [made]
    assert Path(made).read_text() == "an edit saved while the restore ran"


def test_force_replaces_a_file_edited_after_the_first_check(layout, tmp_path):
    made = str(tmp_path / "made.txt")
    entry = stored_in_two(layout, tmp_path, str(tmp_path / "out"), made)
    put(made, "mine")
    restore.restore(layout, entry, "run-1", NAME, {}, force=True)
    assert Path(made).read_text() == "C"


@pytest.mark.parametrize("change", ["same-length content", "permissions"])
def test_an_edit_that_keeps_the_size_is_noticed(layout, tmp_path, change):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    path = f"{out}/a.txt"
    put(path, "same size")
    written_by_zest(layout, out)
    then = os.stat(path)
    if change == "permissions":
        os.chmod(path, 0o600 if then.st_mode & 0o100 == 0 else 0o644)
    else:
        put(path, "SAME SIZE")
        os.utime(path, ns=(then.st_atime_ns, then.st_mtime_ns + 5_000_000_000))
    assert restore.blocked(layout, entry) == [path]
    with pytest.raises(restore.RestoreBlocked):
        restore.restore(layout, entry, "run-1", NAME, {})


def test_a_directory_holding_a_file_zest_didnt_write_stops_the_restore_of_a_created_file(layout, tmp_path):
    made = str(tmp_path / "made.txt")
    entry = stored_in_two(layout, tmp_path, str(tmp_path / "out"), made)
    put(f"{made}/mine.txt", "mine")
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [f"{made}/mine.txt"]
    assert Path(made, "mine.txt").read_text() == "mine"


def test_an_empty_directory_where_a_created_file_belongs_is_replaced(layout, tmp_path):
    made = str(tmp_path / "made.txt")
    entry = stored_in_two(layout, tmp_path, str(tmp_path / "out"), made)
    os.makedirs(f"{made}/empty")
    assert restore.blocked(layout, entry) == []
    restore.restore(layout, entry, "run-1", NAME, {})
    assert Path(made).read_text() == "C"


def test_an_entry_lost_during_a_restore_leaves_nothing_that_is_rescued_or_up_to_date(layout, tmp_path, monkeypatch):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    behind = (("seed", "int", "1"),)

    def entry_lost(*args):
        raise entries.EntryGone(entry.path)

    monkeypatch.setattr(restore, "_write", entry_lost)
    with pytest.raises(entries.EntryGone):
        restore.restore(layout, entry, "run-1", NAME, {out: behind})
    manifest = manifests.read(layout, out)
    assert manifest is not None and manifest.state == manifests.ManifestState.WRITTEN and manifest.entry is None
    assert manifest.values == behind
    assert facts.location_state(layout, out, NAME, True) == facts.LocationState.OTHER
    assert restore.empty(layout, out, manifest) == []


def test_a_restore_stopped_by_a_late_edit_leaves_no_location_being_written(layout, tmp_path, monkeypatch):
    first = str(tmp_path / "first")
    second = str(tmp_path / "second")
    (tmp_path / "src-1").write_bytes(b"1")
    (tmp_path / "src-2").write_bytes(b"2")
    files = (
        entries.OutFile("", entries.FileKind.DIR, 0o755),
        entries.OutFile("a.txt", entries.FileKind.FILE, 0o644, 1, b"a" * 32, None, str(tmp_path / "src-1")),
        entries.OutFile("z.txt", entries.FileKind.FILE, 0o644, 1, b"z" * 32, None, str(tmp_path / "src-2")),
    )
    new = entries.NewEntry(
        "t", "tid", "ef" * 32, (), b"r" * 32, 1.0, 100.0, None, (), b"v", (), {},
        [entries.OutLocation(first, files[:2]), entries.OutLocation(second, files)],
    )  # fmt: skip
    entries.store(layout, new)
    entry = entries.read(layout, "tid", "ef" * 32)
    assert entry is not None
    for location in (first, second):
        put(f"{location}/a.txt", "zest's old a")
        put(f"{location}/z.txt", "zest's old z")
        written_by_zest(layout, location)
    real = restore._write
    calls = []

    def write_then_edit(*args):
        real(*args)
        calls.append(args[1])
        if len(calls) == 1:
            put(f"{second}/a.txt", "an edit saved while the restore ran")

    monkeypatch.setattr(restore, "_write", write_then_edit)
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [f"{second}/a.txt"]
    assert Path(second, "a.txt").read_text() == "an edit saved while the restore ran"
    for location in (first, second):
        manifest = manifests.read(layout, location)
        assert manifest is not None and manifest.state == manifests.ManifestState.WRITTEN
    stopped = manifests.read(layout, second)
    assert stopped is not None and stopped.entry is None
    moved = restore.empty(layout, second, stopped)
    assert [m.original for m in moved] == [f"{second}/a.txt"]
    assert not os.path.exists(f"{second}/z.txt")


# files that change or arrive around a restore -----------------------------------------------------------------


def test_an_edit_that_keeps_size_time_and_permissions_is_noticed(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    path = f"{out}/a.txt"
    put(path, "same size")
    written_by_zest(layout, out)
    then = os.stat(path)
    put(path, "SAME SIZE")
    os.utime(path, ns=(then.st_atime_ns, then.st_mtime_ns))
    assert restore.blocked(layout, entry) == [path]


def test_a_change_of_metadata_alone_is_not_an_edit(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(f"{out}/a.txt", "zest's")
    manifests.finish(layout, out, "r", "z:t", entry=NAME)
    os.link(f"{out}/a.txt", tmp_path / "second-name")  # moves the change time only
    assert restore.blocked(layout, entry) == []
    assert facts.location_state(layout, out, NAME, True) == facts.LocationState.HOLDS


def test_a_local_output_of_the_location_is_not_removed_by_restoring_an_entry_without_it(layout, tmp_path):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    put(f"{out}/waves/b.vcd", "only here")
    manifests.finish(layout, out, "r", "z:t", local=["waves/**"])
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [f"{out}/waves/b.vcd"]
    with pytest.raises(restore.RestoreBlocked):
        restore.empty(layout, out, manifests.read(layout, out), destroy=True, verify=True)
    assert Path(out, "waves", "b.vcd").read_text() == "only here"
    assert restore.empty(layout, out, manifests.read(layout, out)) == []  # emptying before a run deletes it


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("arrives", ["file", "link"])
def test_a_file_that_arrives_during_a_restore_is_not_written_over(layout, tmp_path, monkeypatch, large, arrives):
    out = str(tmp_path / "out")
    content = b"A" * (entries.LARGE if large else 1)
    entry = stored(layout, tmp_path, out, {"a.txt": content})
    target = tmp_path / "target"
    target.write_text("elsewhere")
    real = restore.create

    def arrive(e, f, path):
        if arrives == "file":
            put(path, "mine")
        else:
            os.symlink(target, path)
        real(e, f, path)

    monkeypatch.setattr(restore, "create", arrive)
    with pytest.raises(restore.RestoreBlocked) as stop:
        restore.restore(layout, entry, "run-1", NAME, {})
    assert stop.value.paths == [f"{out}/a.txt"]
    assert Path(out, "a.txt").read_text() == ("mine" if arrives == "file" else "elsewhere")
    assert target.read_text() == "elsewhere"
    assert restore.blocked(layout, entry) == [f"{out}/a.txt"]


def test_a_file_added_during_a_restore_is_not_claimed_as_zests(layout, tmp_path, monkeypatch):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    real = restore._write

    def write_then_add(*args):
        real(*args)
        put(f"{out}/notes.txt", "mine")

    monkeypatch.setattr(restore, "_write", write_then_add)
    restore.restore(layout, entry, "run-1", NAME, {})
    manifest = manifests.read(layout, out)
    assert manifest is not None and "notes.txt" not in manifest.files
    assert restore.blocked(layout, entry) == [f"{out}/notes.txt"]


def test_an_inline_entry_evicted_during_a_restore_is_a_miss(layout, tmp_path, monkeypatch):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A"})
    real = restore._write

    def write_then_evict(*args):
        real(*args)
        os.unlink(entry.path)

    monkeypatch.setattr(restore, "_write", write_then_evict)
    with pytest.raises(entries.EntryGone):
        restore.restore(layout, entry, "run-1", NAME, {})


@pytest.mark.parametrize("step", ["writing", "clearing"])
def test_a_restore_that_cant_finish_leaves_nothing_of_its_own_in_the_way(layout, tmp_path, monkeypatch, step):
    out = str(tmp_path / "out")
    entry = stored(layout, tmp_path, out, {"a.txt": b"A", "b.txt": b"B"})
    put(f"{out}/a.txt", "zest's old")
    put(f"{out}/b.txt", "zest's old")
    written_by_zest(layout, out)
    with monkeypatch.context() as broken:
        if step == "writing":
            real = os.chmod

            def full(path, mode):
                if str(path).endswith("b.txt"):
                    raise OSError(28, "No space left on device", str(path))
                real(path, mode)

            broken.setattr(restore.os, "chmod", full)
        else:
            real_unlink = os.unlink

            def busy(path, *args, **kwargs):
                if str(path).endswith("b.txt"):
                    raise OSError(16, "Device or resource busy", str(path))
                real_unlink(path, *args, **kwargs)

            broken.setattr(restore.os, "unlink", busy)
        with pytest.raises(OSError):
            restore.restore(layout, entry, "run-1", NAME, {})
    manifest = manifests.read(layout, out)
    assert manifest is not None and manifest.state == manifests.ManifestState.WRITTEN and manifest.entry is None
    assert restore.blocked(layout, entry) == []
    restore.restore(layout, entry, "run-1", NAME, {})
    assert Path(out, "b.txt").read_text() == "B"


@pytest.mark.parametrize("change", ["linked parent", "permissions"])
def test_a_local_copy_reached_through_a_link_or_with_other_permissions_is_not_intact(layout, tmp_path, change):
    content = b"W" * 5000
    out = tmp_path / "out"
    entry, _ = local_entry(layout, tmp_path, str(out), hashlib.sha256(content).digest())
    path = out / "waves" / "big.vcd"
    put(str(path), content.decode())
    path.chmod(0o644)
    assert restore.local_intact(entry)
    if change == "permissions":
        path.chmod(0o600)
    else:
        (out / "waves").rename(tmp_path / "elsewhere")
        os.symlink(tmp_path / "elsewhere", out / "waves")
    assert not restore.local_intact(entry)


def test_a_local_file_edited_after_it_was_hashed_isnt_stored(layout, tmp_path):
    path = tmp_path / "big.vcd"
    path.write_bytes(b"W")
    seen = hashing.stat_key(os.stat(path))
    path.write_bytes(b"edited")
    files = (entries.OutFile("big.vcd", entries.FileKind.FILE, 0o644, 1, b"w" * 32, None, str(path), "", seen, True),)
    new = entries.NewEntry(
        "t", "tid", "12" * 32, (), b"r" * 32, 1.0, 100.0, None, (), b"v", (), {},
        [entries.OutLocation(str(tmp_path), files)],
    )  # fmt: skip
    with pytest.raises(entries.SourceChanged):
        entries.store(layout, new)
