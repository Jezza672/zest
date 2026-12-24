"""Usage totals, folding, eviction by worth, `--cache --clear` and the `--cache` report (wiki Architecture §6, J35)."""

import os

import pytest
from liveness_fakes import FakeMachine

from zest.core import times
from zest.session import cache
from zest.session import clear as session_clear
from zest.session.loading import Project
from zest.state import atomic, entries, evict, history, layout, live, logs, manifests, tidy, usage
from zest.surfaces import reports

NOW = 1_800_000_000.0
WEEK = evict.WEEK


@pytest.fixture
def lay(tmp_path):
    return layout.create_root(str(tmp_path / "project"))


@pytest.fixture
def observer(lay):
    return live.Observer(lay, machine=FakeMachine("boot", "ns"))


def put(lay, tmp_path, task, key, data_size, duration, age=0.0, log=None):
    """Store an entry whose single output file has `data_size` bytes, last used `age` seconds before NOW."""
    source = tmp_path / f"src-{task}-{key}"
    source.write_bytes(b"x" * data_size)
    out = entries.OutFile("f", entries.FileKind.FILE, 0o644, data_size, b"d" * 32, None, str(source))
    new = entries.NewEntry(
        f"/p/Zestfile.py:{task}", task, key, (), b"r" * 32, duration, 1.0, log, (), b"v", (), {},
        [entries.OutLocation(str(tmp_path / "out"), (out,))],
    )  # fmt: skip
    stored = entries.store(lay, new)
    os.utime(entries.entry_path(lay, task, key), (NOW - age, NOW - age))
    return stored


def record(lay, name, stored, duration=1.0):
    """Write the usage record of an invocation that stored the entries in `stored`, given as (task, key, size)."""
    names = [(f"{t}/{k}", s) for t, k, s in stored]
    usage.write(
        lay,
        usage.UsageRecord(
            name,
            added=tuple(usage.Added(n, s, duration) for n, s in names),
            tasks=tuple((t, f"/p/Zestfile.py:{t}") for t in dict.fromkeys(t for t, _, _ in stored)),
        ),
    )


def test_worth_is_the_time_to_recreate_over_the_size():
    assert evict.worth(10.0, 1000, NOW, NOW) == pytest.approx(0.01)
    assert evict.worth(10.0, 2000, NOW, NOW) == pytest.approx(0.005)
    assert evict.worth(20.0, 1000, NOW, NOW) == pytest.approx(0.02)


def test_worth_halves_for_every_week_since_the_last_use():
    assert evict.worth(10.0, 1000, NOW - WEEK, NOW) == pytest.approx(0.005)
    assert evict.worth(10.0, 1000, NOW - 3 * WEEK, NOW) == pytest.approx(0.00125)
    assert evict.worth(10.0, 1000, NOW + WEEK, NOW) == pytest.approx(0.01)


def test_an_entry_is_charged_its_header_and_whole_blocks(lay, tmp_path):
    small = put(lay, tmp_path, "t", "aa", 1, 1.0)
    assert small.size == entries.BLOCK
    two_blocks = put(lay, tmp_path, "t", "bb", entries.BLOCK + 1, 1.0)
    assert two_blocks.size % entries.BLOCK == 0
    assert two_blocks.size >= 2 * entries.BLOCK
    header = entries.read_header(lay, "t", "bb")
    assert header is not None and header.size == two_blocks.size


def test_a_log_is_charged_whole_blocks(lay):
    os.makedirs(lay.sub("logs"))
    with open(logs.stored_path(lay, "l1"), "wb") as f:
        f.write(b"z" * 5000)
    assert logs.charged(lay, "l1") == 2 * entries.BLOCK
    assert logs.charged(lay, "missing") is None


# usage totals and folding --------------------------------------------------------------------------------------


def test_storing_over_an_entry_reports_what_the_replaced_entry_was_charged(lay, tmp_path):
    first = put(lay, tmp_path, "t", "aa", entries.BLOCK * 3, 1.0)
    source = tmp_path / "again"
    source.write_bytes(b"y")
    out = entries.OutFile("f", entries.FileKind.FILE, 0o644, 1, b"d" * 32, None, str(source))
    new = entries.NewEntry(
        "/p/Zestfile.py:t", "t", "aa", (), b"r" * 32, 1.0, 1.0, None, (), b"v", (), {},
        [entries.OutLocation(str(tmp_path / "out"), (out,))],
    )  # fmt: skip
    assert entries.store(lay, new).replaced == 0
    again = entries.store(lay, new, replace=True)
    assert again.published and again.replaced == first.size
    assert first.size > again.size


def test_a_replaced_entry_is_counted_once(lay):
    tasks = (("t", "/p/Zestfile.py:t"),)
    usage.write(lay, usage.UsageRecord("inv-1", added=(usage.Added("t/aa", 4096, 1.0),), tasks=tasks))
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-2", added=(usage.Added("t/aa", 8192, 1.0),), removed=(usage.Sized("t/aa", 4096),), tasks=tasks
        ),
    )
    found = usage.current(lay)["t"]
    assert (found.size, found.entries) == (8192, 1)


def test_the_saved_state_of_modified_files_is_charged_without_counting_as_a_run(lay):
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-1",
            added=(usage.Added("t/aa", 4096, 2.0), usage.Added("t/state", 8192, 0.0, ran=False)),
            tasks=(("t", "/p/Zestfile.py:t"),),
        ),
    )
    found = usage.current(lay)["t"]
    assert (found.size, found.entries, found.ran, found.ran_seconds) == (12288, 2, 1, 2.0)


def test_the_size_is_the_totals_plus_the_records_that_are_not_folded_yet(lay):
    record(lay, "inv-1", [("t", "aa", 4096)])
    assert usage.cache_size(lay) == 4096
    assert usage.fold(lay) == 1
    record(lay, "inv-2", [("t", "bb", 8192)])
    assert usage.cache_size(lay) == 4096 + 8192
    totals = usage.read_totals(lay)
    assert totals["t"].size == 4096 and totals["t"].entries == 1


def test_totals_hold_size_entries_time_saved_and_typical_duration(lay):
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-1",
            used=(usage.Used("t/aa", 3.0), usage.Used("t/aa", 2.0)),
            added=(usage.Added("t/aa", 4096, 4.0), usage.Added("t/bb", 8192, 2.0)),
            tasks=(("t", "/p/Zestfile.py:t"),),
        ),
    )
    usage.fold(lay)
    found = usage.read_totals(lay)["t"]
    assert found._replace(batches=()) == usage.Totals("/p/Zestfile.py:t", 12288, 2, 5.0, 2, 6.0)
    assert usage.typical_duration(lay, "t") == pytest.approx(3.0)


def test_removed_entries_and_logs_come_off_the_totals(lay):
    usage.write(
        lay,
        usage.UsageRecord("inv-1", added=(usage.Added("t/aa", 4096, 1.0),), logs_added=(usage.Sized("l1", 4096),)),
    )
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-2.evicted", removed=(usage.Sized("t/aa", 4096),), logs_removed=(usage.Sized("l1", 4096),)
        ),
    )
    assert usage.cache_size(lay) == 0
    usage.fold(lay)
    assert usage.cache_size(lay) == 0
    assert usage.read_totals(lay)[usage.LOGS].entries == 0


def test_two_folds_racing_for_a_record_count_it_once(lay, monkeypatch):
    record(lay, "inv-1", [("t", "aa", 4096)])
    record(lay, "inv-2", [("t", "bb", 8192)])
    renamed = []

    class Rival:
        """The `os` module, except that another fold claims the first record just before this one does."""

        def __getattr__(self, name):
            return getattr(os, name)

        def rename(self, src, dst):
            if not renamed:
                renamed.append(src)
                os.rename(src, src + usage.FOLDING + "rival")
            os.rename(src, dst)

    monkeypatch.setattr(atomic, "fs", Rival())
    assert usage.fold(lay) == 1
    monkeypatch.undo()
    folded = usage.read_totals(lay)["t"]
    claimed = os.path.basename(renamed[0])
    assert folded.size == (8192 if claimed == "inv-1" else 4096)
    assert usage.cache_size(lay) == 4096 + 8192, "the record the rival is folding still counts"
    assert usage.recover(lay) == 1, "the tidy-up finishes what the rival left"
    assert usage.read_totals(lay)["t"].size == 4096 + 8192
    assert os.listdir(lay.sub("usage")) == []


def test_a_fold_leaves_no_record_behind(lay):
    record(lay, "inv-1", [("t", "aa", 4096)])
    record(lay, "inv-2", [("t", "bb", 8192)])
    assert usage.fold(lay) == 2
    assert os.listdir(lay.sub("usage")) == []
    assert usage.read_totals(lay)["t"].entries == 2


def test_a_fold_that_cant_write_the_totals_leaves_the_records_it_claimed_and_they_still_count(lay, monkeypatch):
    record(lay, "inv-1", [("t", "aa", 4096)])
    record(lay, "inv-2", [("t", "bb", 8192)])

    def full(path, data):
        raise OSError("no space left")

    monkeypatch.setattr(usage.atomic, "write_atomic", full)
    with pytest.raises(OSError, match="no space"):
        usage.fold(lay)
    monkeypatch.undo()
    assert len(os.listdir(lay.sub("usage"))) == 2
    assert usage.unfolded(lay) == []
    assert usage.read_totals(lay) == {}
    assert usage.cache_size(lay) == 4096 + 8192
    assert usage.recover(lay) == 2
    assert usage.read_totals(lay)["t"].size == 12288
    assert os.listdir(lay.sub("usage")) == []


def test_a_removal_folded_before_the_record_that_stored_the_entry_leaves_nothing_charged(lay):
    usage.write(lay, usage.UsageRecord("inv-1.evicted", removed=(usage.Sized("t/aa", 4096),), tasks=(("t", "/p:t"),)))
    assert usage.fold(lay) == 1
    assert usage.cache_size(lay) == 0
    record(lay, "inv-1", [("t", "aa", 4096)])
    assert usage.fold(lay) == 1
    assert usage.read_totals(lay)["t"].size == 0
    assert usage.cache_size(lay) == 0


def test_a_second_fold_finds_nothing_left(lay):
    record(lay, "inv-1", [("t", "aa", 4096)])
    assert usage.fold(lay) == 1
    assert usage.fold(lay) == 0
    assert usage.read_totals(lay)["t"].size == 4096


def test_a_record_of_another_format_is_dropped_by_a_fold(lay):
    os.makedirs(lay.sub("usage"))
    with open(lay.sub("usage", "old"), "w") as f:
        f.write('{"format": 1}')
    assert usage.fold(lay) == 1
    assert usage.unfolded(lay) == []
    assert usage.read_totals(lay) == {}


# eviction -------------------------------------------------------------------------------------------------------


def fill(lay, tmp_path, specs):
    """Store entries given as (task, key, bytes, duration, age) and write one usage record for them."""
    sizes = [(t, k, put(lay, tmp_path, t, k, n, d, age).size) for t, k, n, d, age in specs]
    record(lay, "inv-fill", sizes)
    return sizes


def test_nothing_is_evicted_while_the_cache_is_under_its_size(lay, tmp_path, observer):
    fill(lay, tmp_path, [("a", "01", 10_000, 1.0, 0)])
    assert evict.evict(lay, observer, 10**9, "inv-1", NOW) is None
    assert os.path.exists(entries.entry_path(lay, "a", "01"))


def test_the_entry_that_is_cheapest_for_its_size_goes_first(lay, tmp_path, observer):
    fill(lay, tmp_path, [("a", "01", 40_000, 10.0, 0), ("b", "02", 40_000, 1.0, 0), ("c", "03", 40_000, 5.0, 0)])
    done = evict.evict(lay, observer, 110_000, "inv-1", NOW)
    assert done is not None and done.entries == 1
    assert not os.path.exists(entries.entry_path(lay, "b", "02"))
    assert os.path.exists(entries.entry_path(lay, "a", "01"))
    assert os.path.exists(entries.entry_path(lay, "c", "03"))


def test_a_large_entry_goes_before_a_small_one_of_the_same_cost(lay, tmp_path, observer):
    fill(lay, tmp_path, [("big", "01", 100_000, 2.0, 0), ("small", "02", 10_000, 2.0, 0)])
    evict.evict(lay, observer, 100_000, "inv-1", NOW)
    assert not os.path.exists(entries.entry_path(lay, "big", "01"))
    assert os.path.exists(entries.entry_path(lay, "small", "02"))


def test_an_entry_unused_for_weeks_goes_before_a_fresh_one_that_is_worth_less(lay, tmp_path, observer):
    fill(lay, tmp_path, [("old", "01", 40_000, 8.0, 4 * WEEK), ("fresh", "02", 40_000, 1.0, 0)])
    evict.evict(lay, observer, 60_000, "inv-1", NOW)
    assert not os.path.exists(entries.entry_path(lay, "old", "01"))
    assert os.path.exists(entries.entry_path(lay, "fresh", "02"))


def test_eviction_goes_down_to_eighty_percent_of_the_size(lay, tmp_path, observer):
    specs = [("t", f"{i:02d}", 40_000, float(i + 1), 0) for i in range(10)]
    sizes = fill(lay, tmp_path, specs)
    total = sum(s for _, _, s in sizes)
    limit = total - 1
    evict.evict(lay, observer, limit, "inv-1", NOW)
    size = usage.cache_size(lay)
    assert size <= limit * evict.LOW_WATER
    assert size > limit * evict.LOW_WATER - sizes[0][2]
    kept = sorted(os.listdir(lay.sub("cache", "t")))
    assert kept == [f"{i:02d}" for i in range(10 - len(kept), 10)], "the most worthy entries are the ones kept"


def test_eviction_records_what_it_removed_so_that_the_next_check_sees_it(lay, tmp_path, observer):
    fill(lay, tmp_path, [("t", "01", 40_000, 1.0, 0), ("t", "02", 40_000, 2.0, 0)])
    limit = 60_000
    assert evict.evict(lay, observer, limit, "inv-1", NOW) is not None
    assert os.path.exists(lay.sub("usage", "inv-1.evicted"))
    assert usage.cache_size(lay) <= limit
    assert evict.evict(lay, observer, limit, "inv-2", NOW) is None
    assert usage.fold(lay) == 2
    assert usage.cache_size(lay) <= limit


def test_evicted_entries_are_moved_to_trash(lay, tmp_path, observer):
    fill(lay, tmp_path, [("t", "01", 40_000, 1.0, 0), ("t", "02", 40_000, 2.0, 0)])
    evict.evict(lay, observer, 60_000, "inv-1", NOW)
    assert len(os.listdir(lay.trash)) == 1


def test_an_entry_another_invocation_already_evicted_is_skipped(lay, tmp_path, observer, monkeypatch):
    fill(lay, tmp_path, [("t", "01", 40_000, 1.0, 0), ("t", "02", 40_000, 2.0, 0)])
    real = atomic.move_to_trash

    def rival(trash, path):
        if path.endswith("01"):
            real(trash, path)  # the other invocation got there first
        return real(trash, path)

    monkeypatch.setattr(atomic, "move_to_trash", rival)
    done = evict.evict(lay, observer, 60_000, "inv-1", NOW)
    assert done is not None
    assert not os.path.exists(entries.entry_path(lay, "t", "02")), "it went on to the next entry"


def put_log(lay, log_id, size, age=0.0):
    os.makedirs(lay.sub("logs"), exist_ok=True)
    path = logs.stored_path(lay, log_id)
    with open(path, "wb") as f:
        f.write(b"l" * size)
    os.utime(path, (NOW - age, NOW - age))


def history_for(lay, assignment, log):
    history.write(
        lay,
        history.RunRecord(
            "/p/Zestfile.py:t", "t", assignment, (), history.Outcome.OK, 1.0, 1.0, None, None, log, None, (), ()
        ),
    )


def test_logs_count_towards_the_size_and_those_nothing_refers_to_go_first(lay, tmp_path, observer):
    put_log(lay, "orphan", 4096, age=100)
    put_log(lay, "held", 4096, age=50)
    history_for(lay, "asg", "held")
    usage.write(
        lay,
        usage.UsageRecord("inv-1", logs_added=(usage.Sized("orphan", 4096), usage.Sized("held", 4096))),
    )
    assert usage.cache_size(lay) == 8192
    done = evict.evict(lay, observer, 6000, "inv-2", NOW)
    assert done is not None and done.logs == 1
    assert not os.path.exists(logs.stored_path(lay, "orphan"))
    assert os.path.exists(logs.stored_path(lay, "held")), "a log history refers to stays while there is room"


def test_logs_only_history_refers_to_go_oldest_first_when_the_cache_is_still_over(lay, tmp_path, observer):
    for log_id, age in (("old", 300), ("mid", 200), ("new", 100)):
        put_log(lay, log_id, 4096, age=age)
        history_for(lay, log_id, log_id)
    usage.write(lay, usage.UsageRecord("inv-1", logs_added=tuple(usage.Sized(n, 4096) for n in ("old", "mid", "new"))))
    done = evict.evict(lay, observer, 10_000, "inv-2", NOW)
    assert done is not None and done.logs == 2
    assert not os.path.exists(logs.stored_path(lay, "old"))
    assert not os.path.exists(logs.stored_path(lay, "mid"))
    assert os.path.exists(logs.stored_path(lay, "new"))


def test_a_log_an_entry_refers_to_is_not_removed_as_unreferenced(lay, tmp_path, observer):
    put(lay, tmp_path, "t", "01", 100, 1.0, log="inv-1-run")
    put_log(lay, "inv-1-run", 4096)
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-1", added=(usage.Added("t/01", 4096, 1.0),), logs_added=(usage.Sized("inv-1-run", 4096),)
        ),
    )
    done = evict.evict(lay, observer, 6000, "inv-2", NOW)
    assert done is not None and (done.entries, done.logs) == (1, 0)
    assert os.path.exists(logs.stored_path(lay, "inv-1-run"))


def test_a_log_newer_than_a_live_invocation_is_kept_even_when_nothing_refers_to_it(lay, tmp_path):
    put_log(lay, "fresh", 4096, age=0)
    usage.write(lay, usage.UsageRecord("inv-1", logs_added=(usage.Sized("fresh", 4096),)))
    started = NOW - 10
    os.makedirs(lay.live)
    machine = FakeMachine("boot", "ns")
    machine.processes[77] = 1
    with open(os.path.join(lay.live, f"{int(started * 1e9):x}-4d"), "w") as f:
        f.write("pid 77\nhost h\nboot boot\nnamespace ns\ncounter 0\n")
    watcher = live.Observer(lay, machine=machine)
    assert watcher.oldest_live_start() == pytest.approx(started)
    evict.evict(lay, watcher, 1000, "inv-2", NOW)
    assert os.path.exists(logs.stored_path(lay, "fresh"))


# --cache --clear -------------------------------------------------------------------------------------------------


def test_clear_removes_every_entry_and_keeps_the_modifies_records_and_history(lay, tmp_path):
    fill(lay, tmp_path, [("a", "01", 10_000, 1.0, 0), ("b", "02", 10_000, 1.0, 0)])
    os.makedirs(lay.sub("modifies", "a", "k"))
    with open(lay.sub("modifies", "a", "k", "record"), "w") as f:
        f.write("{}")
    history_for(lay, "asg", None)
    done = evict.clear(lay, "inv-clear")
    assert done.entries == 2
    assert not os.path.exists(entries.entry_path(lay, "a", "01"))
    assert not os.path.exists(entries.entry_path(lay, "b", "02"))
    assert os.path.exists(lay.sub("modifies", "a", "k", "record"))
    assert history.read(lay, "t", "asg") is not None
    assert usage.cache_size(lay) == 0


def test_clear_of_a_project_without_a_cache_removes_nothing(lay):
    assert evict.clear(lay, "inv-clear") == evict.Evicted(0, 0, 0)
    assert not os.path.exists(lay.sub("usage"))


# the --cache report -------------------------------------------------------------------------------------------------


def test_usage_by_task_has_the_space_and_the_time_saved(lay, tmp_path):
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-1",
            used=(usage.Used("a/01", 7.5),),
            added=(usage.Added("a/01", 4096, 2.0), usage.Added("b/02", 8192, 1.0)),
            tasks=(("a", "/p/Zestfile.py:alpha"), ("b", "/p/Zestfile.py:beta")),
        ),
    )
    root = str(tmp_path / "project")
    found = cache.usage_of(Project(root, "/p/Zestfile.py", root), 5000)
    assert [(r.task, r.size, r.entries, r.saved) for r in found.tasks] == [
        ("alpha", 4096, 1, 7.5),
        ("beta", 8192, 1, 0.0),
    ]
    assert found.total == 12288 and found.limit == 5000


def test_the_report_names_each_task_with_its_size_and_time_and_the_total_against_the_limit():
    text = reports.cache_usage([("alpha", 48_200, 2, 0.2), ("beta", 4096, 1, 125.0)], 52_296, 150_000)
    alpha, beta, total = (line for line in text.splitlines() if line and not line.startswith("Cache"))
    assert "alpha" in alpha and "48.2 KB" in alpha and "2 entries" in alpha and "0.2s" in alpha
    assert "beta" in beta and "4.1 KB" in beta and "1 entry" in beta and "2m05s" in beta
    assert total == "Total 52.3 KB of 150.0 KB"


def test_an_empty_cache_is_reported_as_empty():
    assert "(empty)" in reports.cache_usage([], 0, 5_000_000_000)


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0 B"),
        (512, "512 B"),
        (999, "999 B"),
        (1000, "1.0 KB"),
        (1500, "1.5 KB"),
        (3_000_000, "3.0 MB"),
        (5_000_000_000, "5.0 GB"),
    ],
)
def test_sizes_are_worded_in_the_largest_unit(size, text):
    assert reports.size_text(size) == text


@pytest.mark.parametrize(
    ("seconds", "text"), [(0.04, "0.0s"), (0.25, "0.2s"), (9.9, "9.9s"), (45, "45s"), (192, "3m12s"), (7440, "2h04m")]
)
def test_times_are_worded_in_the_largest_unit(seconds, text):
    assert times.duration_text(seconds, tenths=True) == text


def test_a_file_stored_apart_from_its_entry_is_charged_in_whole_blocks(lay, tmp_path):
    size = entries.LARGE + 1
    stored = put(lay, tmp_path, "t", "aa", size, 1.0)
    on_disk = os.path.getsize(os.path.join(entries.entry_path(lay, "t", "aa"), "entry"))
    assert stored.size == entries.charged(on_disk) + entries.charged(size)
    assert entries.charged(size) > size
    assert stored.size % entries.BLOCK == 0
    header = entries.read_header(lay, "t", "aa")
    assert header is not None and header.size == stored.size


def test_a_cache_exactly_at_its_limit_is_not_evicted(lay, tmp_path, observer):
    sizes = fill(lay, tmp_path, [("a", "01", 10_000, 1.0, 0), ("b", "02", 10_000, 2.0, 0)])
    total = sum(s for _, _, s in sizes)
    assert evict.evict(lay, observer, total, "inv-1", NOW) is None
    assert evict.evict(lay, observer, total - 1, "inv-2", NOW) is not None


def test_the_record_of_an_eviction_names_the_tasks_whose_entries_went(lay, tmp_path, observer):
    fill(lay, tmp_path, [("a", "01", 40_000, 1.0, 0), ("b", "02", 40_000, 20.0, 0)])
    evict.evict(lay, observer, 60_000, "inv-1", NOW)
    written = usage.read(lay.sub("usage", "inv-1.evicted"))
    assert written is not None
    assert [r.name for r in written.removed] == ["a/01"]
    assert written.tasks == (("a", "/p/Zestfile.py:a"),)


def test_every_log_nothing_refers_to_goes_before_any_entry(lay, tmp_path, observer):
    fill(lay, tmp_path, [("t", "01", 40_000, 5.0, 0)])
    for log_id in ("orphan-1", "orphan-2", "orphan-3"):
        put_log(lay, log_id, 4096, age=100)
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-logs", logs_added=tuple(usage.Sized(n, 4096) for n in ("orphan-1", "orphan-2", "orphan-3"))
        ),
    )
    total = usage.cache_size(lay)
    done = evict.evict(lay, observer, int((total - 3 * 4096) / evict.LOW_WATER), "inv-2", NOW)
    assert done is not None and (done.entries, done.logs) == (0, 3)
    assert os.path.exists(entries.entry_path(lay, "t", "01"))
    assert os.listdir(lay.sub("logs")) == []


def test_after_the_entries_the_log_of_an_evicted_entry_goes_before_an_older_log_only_history_refers_to(
    lay, tmp_path, observer, monkeypatch
):
    sizes = [
        (t, k, put(lay, tmp_path, t, k, 40_000, d, log=f"log-{t}").size)
        for t, k, d in (("a", "01", 1.0), ("b", "02", 10.0))
    ]
    record(lay, "inv-fill", sizes)
    put_log(lay, "log-a", 4096, age=10)
    put_log(lay, "log-b", 4096, age=20)
    put_log(lay, "log-history", 4096, age=300)
    history_for(lay, "asg", "log-history")
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-logs", logs_added=tuple(usage.Sized(n, 4096) for n in ("log-a", "log-b", "log-history"))
        ),
    )
    total = usage.cache_size(lay)
    limit = int((total - sizes[0][2] - 4000) / evict.LOW_WATER)
    assert total > limit
    real = atomic.move_to_trash

    def rival_holds_b(trash, path):
        if path == entries.entry_path(lay, "b", "02"):
            raise FileNotFoundError(path)
        return real(trash, path)

    monkeypatch.setattr(atomic, "move_to_trash", rival_holds_b)
    done = evict.evict(lay, observer, limit, "inv-2", NOW)
    assert done is not None and (done.entries, done.logs) == (1, 1)
    assert not os.path.exists(logs.stored_path(lay, "log-a")), "its entry went, so nothing but its age keeps it"
    assert os.path.exists(logs.stored_path(lay, "log-b")), "an entry that is still there refers to it"
    assert os.path.exists(logs.stored_path(lay, "log-history")), "older, but history refers to it"


# --cache --clear, the logs and the manifests ---------------------------------------------------------------------


def test_clear_keeps_the_logs_and_the_manifests(lay, tmp_path):
    fill(lay, tmp_path, [("a", "01", 10_000, 1.0, 0)])
    put_log(lay, "kept-log", 4096)
    usage.write(lay, usage.UsageRecord("inv-logs", logs_added=(usage.Sized("kept-log", 4096),)))
    location = tmp_path / "out"
    location.mkdir()
    manifests.begin(lay, str(location), "run", "/p/Zestfile.py:a")
    assert evict.clear(lay, "inv-clear").entries == 1
    assert os.path.exists(logs.stored_path(lay, "kept-log"))
    assert os.path.exists(manifests.path_of(lay, str(location)))
    assert usage.cache_size(lay) == 4096, "the log is still charged"


def test_clear_starts_a_tidy_up_when_it_removed_entries_and_not_otherwise(lay, tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(tidy, "spawn", started.append)
    project = Project(lay.root, "/p/Zestfile.py", lay.root)
    assert session_clear.clear(project) == 0
    assert started == []
    fill(lay, tmp_path, [("a", "01", 10_000, 1.0, 0)])
    assert session_clear.clear(project) == 1
    assert started == [lay.root]


# the --cache rows -------------------------------------------------------------------------------------------------


def test_usage_by_task_is_sorted_by_name_and_ends_with_the_logs(lay, tmp_path):
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-1",
            added=(usage.Added("z/01", 4096, 1.0), usage.Added("a/02", 4096, 1.0)),
            logs_added=(usage.Sized("l1", 4096), usage.Sized("l2", 8192)),
            tasks=(("z", "/p/Zestfile.py:zeta"), ("a", "/p/Zestfile.py:alpha")),
        ),
    )
    root = str(tmp_path / "project")
    found = cache.usage_of(Project(root, "/p/Zestfile.py", root), 5000)
    assert [(r.task, r.size, r.entries) for r in found.tasks] == [
        ("alpha", 4096, 1),
        ("zeta", 4096, 1),
        ("logs", 12288, 2),
    ]
    assert found.total == 20480


def test_a_task_with_saved_time_and_no_entries_is_listed_and_one_with_neither_is_not(lay, tmp_path):
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-1",
            used=(usage.Used("a/01", 3.0),),
            added=(usage.Added("a/01", 4096, 1.0), usage.Added("b/02", 4096, 1.0)),
            tasks=(("a", "/p/Zestfile.py:alpha"), ("b", "/p/Zestfile.py:beta")),
        ),
    )
    usage.write(
        lay,
        usage.UsageRecord(
            "inv-2.cleared",
            removed=(usage.Sized("a/01", 4096), usage.Sized("b/02", 4096)),
            tasks=(("a", "/p/Zestfile.py:alpha"), ("b", "/p/Zestfile.py:beta")),
        ),
    )
    root = str(tmp_path / "project")
    found = cache.usage_of(Project(root, "/p/Zestfile.py", root), 5000)
    assert [(r.task, r.size, r.entries, r.saved) for r in found.tasks] == [("alpha", 0, 0, 3.0)]


def test_a_project_without_a_cache_has_no_rows(tmp_path):
    root = str(tmp_path / "project")
    found = cache.usage_of(Project(root, "/p/Zestfile.py", root), 5000)
    assert found.tasks == () and found.total == 0
