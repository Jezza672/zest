"""The tidy-up: when it is due, how it starts, what it folds and removes, and what it leaves for live processes."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from liveness_fakes import FakeMachine

from zest._tidy import main
from zest.state import claims, entries, history, layout, live, manifests, tidy, usage
from zest.state.claims import Kind, Wanted

DAY = tidy.DAY
NOW = time.time()
"""The time the tidy-up is given. It is the real time, so that files a test writes without a time of its own are
newer than the ages it checks and an ordering mistake between the two shows."""


@pytest.fixture(autouse=True)
def no_wait_for_other_machines(monkeypatch):
    """Keep the tidy-up from waiting out the heartbeat timeout for heartbeats it can't judge."""
    monkeypatch.setenv(tidy.WAIT_VARIABLE, "0")


@pytest.fixture
def lay(tmp_path):
    return layout.ensure(str(tmp_path / "project"))


@pytest.fixture
def machine():
    found = FakeMachine("boot", "ns")
    found.processes[100] = 1
    return found


@pytest.fixture
def watcher(lay, machine):
    return live.Observer(lay, machine=machine)


def beat(lay, name, pid, boot="boot", namespace="ns"):
    """Write a heartbeat file by hand, so a test chooses which process it belongs to."""
    os.makedirs(lay.live, exist_ok=True)
    with open(os.path.join(lay.live, name), "w") as f:
        f.write(f"pid {pid}\nhost h\nboot {boot}\nnamespace {namespace}\ncounter 0\n")


def invocation_name(start, pid=100):
    return f"{int(start * 1e9):x}-{pid:x}"


def age(path, written):
    os.utime(path, (written, written))


def write(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


# when a tidy-up is due -------------------------------------------------------------------------------------------


def test_the_first_tidy_up_is_due_a_day_after_dot_zest_was_created(lay):
    created = layout.created_at(lay)
    assert created > 0
    assert not tidy.due(lay, created + DAY - 1)
    assert tidy.due(lay, created + DAY)


def test_the_next_is_due_a_day_after_the_last_complete_one(lay):
    created = layout.created_at(lay)
    write(tidy.tidied_path(lay), f"{created + 5 * DAY}\n")
    assert tidy.last_tidied(lay) == created + 5 * DAY
    assert not tidy.due(lay, created + 6 * DAY - 1)
    assert tidy.due(lay, created + 6 * DAY)


def test_more_than_a_thousand_unfolded_usage_records_make_one_due(lay):
    created = layout.created_at(lay)
    os.makedirs(lay.sub("usage"))
    for i in range(tidy.USAGE_RECORDS):
        write(lay.sub("usage", f"r{i}"))
    assert not tidy.due(lay, created)
    write(lay.sub("usage", "one-more"))
    assert tidy.due(lay, created)


def test_a_dot_zest_whose_creation_record_has_no_time_counts_as_created_at_the_epoch(lay):
    write(lay.sub("state", "probed"), "created\n")
    assert layout.created_at(lay) == 0.0


# starting it ----------------------------------------------------------------------------------------------------


def test_the_tidy_up_starts_as_a_detached_process_with_no_pipes(lay, monkeypatch):
    started = {}

    class Fake:
        def __init__(self, argv, **kwargs):
            started["argv"] = argv
            started.update(kwargs)

        def wait(self):
            started["waited"] = True

    monkeypatch.setattr(subprocess, "Popen", Fake)
    monkeypatch.delenv(tidy.TEST_VARIABLE, raising=False)
    tidy.spawn(lay.root)
    assert started["argv"] == [sys.executable, "-m", "zest._tidy", lay.root]
    assert started["stdin"] == started["stdout"] == started["stderr"] == subprocess.DEVNULL
    assert started["close_fds"] is True
    assert started["start_new_session"] is True
    assert "waited" not in started


def test_the_test_hook_makes_the_start_wait_for_the_process(lay, monkeypatch):
    write(lay.sub("usage", "gone"), "{}")
    monkeypatch.setenv(tidy.TEST_VARIABLE, "1")
    tidy.spawn(lay.root)
    assert usage.unfolded(lay) == []


def test_the_process_takes_the_project_root_and_nothing_else(capsys):
    assert main([]) == 2
    assert main(["a", "b"]) == 2
    assert "started by zest" in capsys.readouterr().err


# one at a time ---------------------------------------------------------------------------------------------------


def test_a_second_tidy_up_does_nothing_while_one_holds_the_claim(lay, watcher):
    own = live.register(lay, "tidy-other")
    holder = claims.Holder("tidy-other", "", "", (), live.Identity("boot", "ns", 100, 1, "tidy-other"))
    taken = claims.take(lay, watcher, [Wanted(Kind.KEY, tidy.NAME)], holder)
    assert isinstance(taken, claims.Taken)
    assert tidy.run_exclusive(lay.root, NOW) is None
    claims.release(lay, taken.refs)
    live.unregister(own)
    assert tidy.run_exclusive(lay.root, NOW) is not None


def test_a_complete_tidy_up_records_when_it_finished_and_gives_back_its_claim(lay):
    done = tidy.run_exclusive(lay.root, NOW)
    assert done is not None and done.complete
    assert tidy.last_tidied(lay) == NOW
    assert not [n for n in os.listdir(lay.claims) if n.startswith("c-")]
    assert not [n for n in os.listdir(lay.live) if n.startswith("tidy-")]


def test_a_tidy_up_that_stopped_at_its_limit_leaves_the_next_one_due(lay):
    for i in range(3):
        write(os.path.join(lay.trash, f"t{i}"))
    done = tidy.run_exclusive(lay.root, NOW, tidy.Ages(slice=2))
    assert done is not None and not done.complete and done.removed == 2
    assert tidy.last_tidied(lay) == layout.created_at(lay)


# what it folds and removes -----------------------------------------------------------------------------------------


def test_it_folds_the_usage_records_and_empties_trash(lay, watcher):
    usage.write(lay, usage.UsageRecord("inv-1", added=(usage.Added("t/aa", 4096, 2.0),)))
    write(os.path.join(lay.trash, "entry-1"))
    os.makedirs(os.path.join(lay.trash, "entry-2", "large"))
    done = tidy.tidy(lay, watcher, NOW)
    assert done.folded == 1
    assert os.listdir(lay.trash) == []
    assert usage.read_totals(lay)["t"].size == 4096


def test_it_removes_the_manifests_of_locations_that_no_longer_exist(lay, watcher, tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    for location in (kept, tmp_path / "gone"):
        manifests.begin(lay, str(location), "run", "/p/Zestfile.py:t")
    age(manifests.path_of(lay, str(kept)), NOW - 100)
    age(manifests.path_of(lay, str(tmp_path / "gone")), NOW - 100)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(manifests.path_of(lay, str(kept)))
    assert not os.path.exists(manifests.path_of(lay, str(tmp_path / "gone")))


def test_it_removes_history_unused_for_several_weeks_and_keeps_newer(lay, watcher):
    for name, written in (("old", NOW - 57 * DAY), ("recent", NOW - 55 * DAY)):
        history.write(
            lay, history.RunRecord("/p:t", "t", name, (), history.Outcome.OK, 1.0, 1.0, None, None, None, None, (), ())
        )
        age(history.record_path(lay, "t", name), written)
    tidy.tidy(lay, watcher, NOW)
    assert history.read(lay, "t", "old") is None
    assert history.read(lay, "t", "recent") is not None


def test_it_removes_rescued_files_older_than_a_week(lay, watcher):
    old = write(lay.sub("rescued", "old", "f"))
    new = write(lay.sub("rescued", "new", "f"))
    age(lay.sub("rescued", "old"), NOW - 8 * DAY)
    age(lay.sub("rescued", "new"), NOW - 6 * DAY)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(old) and os.path.exists(new)


def stamped(lay, kind, name, written):
    path = write(lay.sub(*kind, name))
    age(path, written)
    return path


def test_it_removes_listings_logs_and_snapshots_nothing_refers_to(lay, watcher):
    listing = stamped(lay, ("state", "listings"), "dead", NOW - 100)
    log = stamped(lay, ("logs",), "dead-log", NOW - 100)
    snapshot = stamped(lay, ("code", "src"), "abc.py", NOW - 100)
    assert tidy.tidy(lay, watcher, NOW).complete
    assert not os.path.exists(listing) and not os.path.exists(log) and not os.path.exists(snapshot)


def test_it_keeps_what_an_entry_or_a_history_record_refers_to(lay, watcher, tmp_path):
    held_listing = stamped(lay, ("state", "listings"), "l-hist", NOW - 100)
    entry_listing = stamped(lay, ("state", "listings"), "l-entry", NOW - 100)
    entry_log = stamped(lay, ("logs",), "log-entry", NOW - 100)
    history_log = stamped(lay, ("logs",), "log-hist", NOW - 100)
    snapshot = stamped(lay, ("code", "src"), "abc.py", NOW - 100)
    history.write(
        lay,
        history.RunRecord(
            "/p:t", "t", "asg", (), history.Outcome.OK, 1.0, 1.0, None, None, "log-hist", None, ("l-hist",), ("abc",)
        ),
    )
    source = tmp_path / "src"
    source.write_bytes(b"x")
    out = entries.OutFile("f", entries.FileKind.FILE, 0o644, 1, b"d" * 32, None, str(source))
    new = entries.NewEntry(
        "/p:t", "t", "aa", (), b"r" * 32, 1.0, 1.0, "log-entry", ("l-entry",), b"v", (), {},
        [entries.OutLocation(str(tmp_path / "out"), (out,))],
    )  # fmt: skip
    entries.store(lay, new)
    tidy.tidy(lay, watcher, NOW)
    for kept in (held_listing, entry_listing, entry_log, history_log, snapshot):
        assert os.path.exists(kept), kept


def test_a_listing_newer_than_the_oldest_live_invocation_stays(lay, watcher):
    beat(lay, invocation_name(NOW - 50), 100)
    before = stamped(lay, ("state", "listings"), "before", NOW - 80)
    after = stamped(lay, ("state", "listings"), "after", NOW - 20)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(before), "older than every live invocation"
    assert os.path.exists(after), "a live invocation may be about to refer to it"


def test_once_that_invocation_has_stopped_the_listing_goes(lay, watcher, machine):
    beat(lay, invocation_name(NOW - 50), 100)
    after = stamped(lay, ("state", "listings"), "after", NOW - 20)
    del machine.processes[100]
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(after)


def test_it_removes_the_heartbeats_of_stopped_processes_and_keeps_live_ones(lay, watcher, machine):
    machine.processes[200] = 1
    alive = invocation_name(NOW - 50, 100)
    dead = invocation_name(NOW - 60, 300)
    beat(lay, alive, 100)
    beat(lay, dead, 300)
    age(os.path.join(lay.live, dead), NOW - 2 * DAY)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(os.path.join(lay.live, alive))
    assert not os.path.exists(os.path.join(lay.live, dead))


def test_it_keeps_a_recent_heartbeat_of_a_stopped_process_for_the_runs_that_took_over_its_claim(lay, watcher):
    dead = invocation_name(NOW - 60, 300)
    beat(lay, dead, 300)
    age(os.path.join(lay.live, dead), NOW - 60)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(os.path.join(lay.live, dead))


def test_it_keeps_the_heartbeat_of_a_process_on_another_machine(lay, watcher):
    elsewhere = invocation_name(NOW - 50, 100)
    beat(lay, elsewhere, 999, boot="other-boot")
    age(os.path.join(lay.live, elsewhere), NOW - 60)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(os.path.join(lay.live, elsewhere))


def test_it_removes_the_heartbeat_of_a_process_on_another_machine_that_has_not_been_written_for_a_day(lay, watcher):
    elsewhere = invocation_name(NOW - 3 * DAY, 100)
    beat(lay, elsewhere, 999, boot="other-boot")
    age(os.path.join(lay.live, elsewhere), NOW - 2 * DAY)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(os.path.join(lay.live, elsewhere))


def test_the_run_directory_of_a_stopped_invocation_goes_unless_a_job_of_it_is_alive(lay, watcher, machine):
    machine.processes[200] = 1
    crashed = invocation_name(NOW - 50, 300)
    with_job = invocation_name(NOW - 60, 301)
    beat(lay, crashed, 300)
    beat(lay, with_job, 301)
    beat(lay, f"{with_job}.run-1", 200)
    for name in (crashed, with_job):
        write(os.path.join(lay.runs, name, "spec"))
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(os.path.join(lay.runs, crashed))
    assert os.path.exists(os.path.join(lay.runs, with_job))


def test_the_run_directory_of_an_invocation_that_ended_normally_goes_after_a_week(lay, watcher):
    left = write(os.path.join(lay.runs, "ended", "spec"))
    age(os.path.join(lay.runs, "ended"), NOW - 6 * DAY)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(left)
    tidy.tidy(lay, watcher, NOW + 2 * DAY)
    assert not os.path.exists(os.path.join(lay.runs, "ended"))


def test_it_removes_the_claims_of_stopped_processes_and_keeps_live_ones(lay, watcher, machine):
    machine.processes[200] = 1
    beat(lay, "live-inv", 100)
    beat(lay, "dead-inv", 300)
    who = live.Identity("boot", "ns", 100, 1, "live-inv")
    gone = live.Identity("boot", "ns", 300, 1, "dead-inv")
    keep = claims.take(lay, watcher, [Wanted(Kind.PATH, "/p/a")], claims.Holder("live-inv", "r", "", (), who))
    drop = claims.take(lay, watcher, [Wanted(Kind.PATH, "/p/b")], claims.Holder("dead-inv", "r", "", (), gone))
    assert isinstance(keep, claims.Taken) and isinstance(drop, claims.Taken)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(claims.claim_file(lay, Wanted(Kind.PATH, "/p/a")))
    assert not os.path.exists(claims.claim_file(lay, Wanted(Kind.PATH, "/p/b")))


def test_it_removes_markers_whose_claim_is_gone_after_a_day_and_old_take_over_markers(lay, watcher):
    os.makedirs(lay.claims)
    orphan = write(os.path.join(lay.claims, "m-dir", "deadbeef-id"))
    young = write(os.path.join(lay.claims, "m-dir", "cafe-id"))
    take_over = write(os.path.join(lay.claims, "t-xyz-0"))
    for path in (orphan, take_over):
        age(path, NOW - 2 * DAY)
    age(young, NOW - 60)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(orphan) and not os.path.exists(take_over)
    assert os.path.exists(young)


def claimed_record(lay, name, entry, size):
    """Write a usage record and rename it the way a fold claims it, so that the fold looks to have stopped there."""
    path = usage.write(lay, usage.UsageRecord(name, added=(usage.Added(entry, size, 1.0),)))
    os.rename(path, f"{path}{usage.FOLDING}1-ab")


def test_a_fold_that_stopped_before_it_wrote_the_totals_is_finished_by_the_tidy_up(lay, watcher):
    claimed_record(lay, "inv-1", "t/aa", 4096)
    assert usage.cache_size(lay) == 4096
    done = tidy.tidy(lay, watcher, NOW)
    assert done.folded == 1
    assert usage.read_totals(lay)["t"].size == 4096
    assert usage.cache_size(lay) == 4096
    assert os.listdir(lay.sub("usage")) == []


def test_a_batch_whose_totals_were_written_before_the_fold_stopped_is_not_counted_twice(lay, watcher, monkeypatch):
    usage.write(lay, usage.UsageRecord("inv-1", added=(usage.Added("t/aa", 4096, 1.0),)))

    class StopsAfterTheTotals:
        """The `os` module, except that a record can't be removed."""

        def __getattr__(self, name):
            return getattr(os, name)

        def unlink(self, path):
            raise OSError("stopped")

    monkeypatch.setattr(usage.atomic, "fs", StopsAfterTheTotals())
    with pytest.raises(OSError, match="stopped"):
        usage.fold(lay)
    monkeypatch.undo()
    assert usage.cache_size(lay) == 4096
    tidy.tidy(lay, watcher, NOW)
    found = usage.read_totals(lay)["t"]
    assert (found.size, found.entries) == (4096, 1)


def test_a_heartbeat_names_who_writes_it(lay):
    path = live.register(lay, "inv-x")
    who = live.beat_identity(lay, "inv-x")
    assert who is not None and who.pid == os.getpid() and who.beat == "inv-x"
    live.unregister(path)
    assert live.beat_identity(lay, "inv-x") is None
    write(os.path.join(lay.live, "junk"), "no fields")
    assert live.beat_identity(lay, "junk") is None


def test_an_invocation_id_gives_its_start_and_other_names_give_none():
    assert live.invocation_start(invocation_name(1234.5)) == pytest.approx(1234.5)
    assert live.invocation_start(f"{invocation_name(99.0)}.run") == pytest.approx(99.0)
    assert live.invocation_start("tidy-" + invocation_name(5.0)) is None
    assert live.invocation_start("nothex-1") is None


def test_the_totals_a_fold_wrote_are_json_the_scheduler_reads(lay):
    usage.write(lay, usage.UsageRecord("inv-1", added=(usage.Added("t/aa", 4096, 2.0),)))
    tidy.tidy(lay, live.Observer(lay), NOW)
    with open(lay.sub("state", "tasks", "t")) as f:
        assert json.load(f)["typical_duration"] == 2.0


def test_the_logs_it_removes_come_off_the_totals_of_the_cache(lay, watcher):
    log = stamped(lay, ("logs",), "dead-log", NOW - 100)
    with open(log, "wb") as f:
        f.write(b"l" * 5000)
    age(log, NOW - 100)
    usage.write(lay, usage.UsageRecord("inv-1", logs_added=(usage.Sized("dead-log", 8192),)))
    assert usage.cache_size(lay) == 8192
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(log)
    assert usage.cache_size(lay) == 0


def test_a_crashed_invocation_of_another_machine_stops_holding_back_the_removal_after_the_timeout(
    lay, machine, monkeypatch
):
    monkeypatch.setenv(tidy.WAIT_VARIABLE, "0.2")
    beat(lay, invocation_name(NOW - 500, 999), 999, boot="other-boot")
    after = stamped(lay, ("state", "listings"), "after", NOW - 20)
    tidy.tidy(lay, live.Observer(lay, machine=machine, timeout=0.1), NOW)
    assert not os.path.exists(after)


def test_a_claim_of_another_machine_is_swept_only_when_its_heartbeat_is_a_day_old(lay, watcher):
    elsewhere = live.Identity("other-boot", "ns", 999, 1, "inv-far")
    beat(lay, "inv-far", 999, boot="other-boot")
    taken = claims.take(lay, watcher, [Wanted(Kind.PATH, "/p/a")], claims.Holder("inv-far", "r", "", (), elsewhere))
    assert isinstance(taken, claims.Taken)
    claim = claims.claim_file(lay, Wanted(Kind.PATH, "/p/a"))
    age(os.path.join(lay.live, "inv-far"), NOW - 60)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(claim)
    age(os.path.join(lay.live, "inv-far"), NOW - 2 * DAY)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(claim)


def test_an_unremovable_item_doesnt_stop_the_rest(lay, watcher, monkeypatch):
    stuck = write(lay.sub("rescued", "stuck", "f"))
    other = write(lay.sub("rescued", "other", "f"))
    for name in ("stuck", "other"):
        age(lay.sub("rescued", name), NOW - 8 * DAY)
    real = tidy.shutil.rmtree

    def refuses(path):
        if path.endswith("stuck"):
            raise PermissionError(path)
        real(path)

    monkeypatch.setattr(tidy.shutil, "rmtree", refuses)
    tidy.tidy(lay, watcher, NOW)
    assert os.path.exists(stuck) and not os.path.exists(other)


def test_it_removes_old_files_that_interrupted_writes_left(lay, watcher):
    old = stamped(lay, ("state", "tasks"), "t.tmp-host-1-1-ab", NOW - 2 * DAY)
    young = stamped(lay, ("state", "tasks"), "t.tmp-host-1-2-cd", NOW - 60)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(old) and os.path.exists(young)


def test_history_whose_entry_was_restored_recently_is_kept(lay, watcher, tmp_path):
    source = tmp_path / "src"
    source.write_bytes(b"x")
    out = entries.OutFile("f", entries.FileKind.FILE, 0o644, 1, b"d" * 32, None, str(source))
    new = entries.NewEntry(
        "/p:t", "t", "aa", (), b"r" * 32, 1.0, 1.0, None, (), b"v", (), {},
        [entries.OutLocation(str(tmp_path / "out"), (out,))],
    )  # fmt: skip
    entries.store(lay, new)
    age(entries.entry_path(lay, "t", "aa"), NOW - DAY)
    for name, entry in (("restored", "t/aa"), ("unused", None)):
        history.write(
            lay, history.RunRecord("/p:t", "t", name, (), history.Outcome.OK, 1.0, 1.0, None, None, None, entry, (), ())
        )
        age(history.record_path(lay, "t", name), NOW - 60 * DAY)
    tidy.tidy(lay, watcher, NOW)
    assert history.read(lay, "t", "restored") is not None
    assert history.read(lay, "t", "unused") is None


def snapshot_at(lay, tmp_path, name, written):
    return stamped(lay, ("code", "src"), f"{name}.py", written)


def listing_at(lay, tmp_path, name, written):
    return stamped(lay, ("state", "listings"), name, written)


def log_at(lay, tmp_path, name, written):
    return stamped(lay, ("logs",), name, written)


def manifest_at(lay, tmp_path, name, written):
    location = str(tmp_path / f"gone-{name}")
    manifests.begin(lay, location, "run", "/p/Zestfile.py:t")
    path = manifests.path_of(lay, location)
    age(path, written)
    return path


@pytest.mark.parametrize(
    "make", [listing_at, log_at, snapshot_at, manifest_at], ids=["listing", "log", "snapshot", "manifest"]
)
def test_what_is_newer_than_the_oldest_live_invocation_stays_until_that_invocation_has_stopped(
    lay, watcher, machine, tmp_path, make
):
    machine.processes[101] = 1
    beat(lay, invocation_name(NOW - 50, 100), 100)
    beat(lay, invocation_name(NOW - 20, 101), 101)
    older = make(lay, tmp_path, "older", NOW - 80)
    between = make(lay, tmp_path, "between", NOW - 40)
    newest = make(lay, tmp_path, "newest", NOW - 10)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(older), "older than both live invocations"
    assert os.path.exists(between), "the oldest live invocation may be about to refer to it"
    assert os.path.exists(newest)
    del machine.processes[100]
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(between), "older than the one invocation that is left"
    assert os.path.exists(newest)


def test_the_logs_it_removes_leave_the_logs_a_history_record_refers_to_charged(lay, watcher):
    dead = stamped(lay, ("logs",), "dead-log", NOW - 100)
    held = stamped(lay, ("logs",), "held-log", NOW - 100)
    with open(dead, "wb") as f:
        f.write(b"d" * 5000)
    with open(held, "wb") as f:
        f.write(b"h" * 100)
    for path in (dead, held):
        age(path, NOW - 100)
    history.write(
        lay,
        history.RunRecord("/p:t", "t", "asg", (), history.Outcome.OK, 1.0, 1.0, None, None, "held-log", None, (), ()),
    )
    usage.write(
        lay, usage.UsageRecord("inv-1", logs_added=(usage.Sized("dead-log", 8192), usage.Sized("held-log", 4096)))
    )
    assert usage.current(lay)[usage.LOGS].entries == 2
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(dead) and os.path.exists(held)
    found = usage.current(lay)[usage.LOGS]
    assert (found.size, found.entries) == (4096, 1)
    assert usage.cache_size(lay) == 4096


def test_the_removal_of_a_log_is_recorded_for_the_next_check_even_before_it_is_folded(lay, watcher):
    log = stamped(lay, ("logs",), "dead-log", NOW - 100)
    usage.write(lay, usage.UsageRecord("inv-1", logs_added=(usage.Sized("dead-log", 4096),)))
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(log)
    assert [os.path.basename(p).endswith(".tidied") for p in usage.unfolded(lay)] == [True]


def test_it_removes_what_an_interrupted_invocation_left_under_tmp_once_it_is_a_day_old(lay, watcher):
    old = stamped(lay, ("tmp",), "old", NOW - 2 * DAY)
    young = stamped(lay, ("tmp",), "young", NOW - 60)
    old_dir = write(lay.sub("tmp", "dir", "f"))
    age(lay.sub("tmp", "dir"), NOW - 2 * DAY)
    tidy.tidy(lay, watcher, NOW)
    assert not os.path.exists(old) and not os.path.exists(old_dir)
    assert os.path.exists(young)


@pytest.fixture
def this_machine():
    """Make `live` ask the platform again for the lines a heartbeat has about where it runs."""
    live._machine_text.cache_clear()
    yield
    live._machine_text.cache_clear()


def test_a_heartbeat_has_the_boot_id_and_pid_namespace_of_the_process_that_writes_it(lay, monkeypatch, this_machine):
    monkeypatch.setattr(live.adapter, "boot_id", lambda: "boot-x")
    monkeypatch.setattr(live.adapter, "pid_namespace", lambda: "ns-x")
    path = live.register(lay, "inv-x")
    text = Path(path).read_text()
    assert "boot boot-x\n" in text and "namespace ns-x\n" in text
    who = live.beat_identity(lay, "inv-x")
    assert who is not None and (who.boot, who.namespace) == ("boot-x", "ns-x")
    assert "boot boot-x\nnamespace ns-x\ncounter 3\n" in live._text(3).decode()


def test_a_heartbeat_leaves_the_boot_id_empty_where_the_platform_has_none(lay, monkeypatch, this_machine):
    def unknown():
        raise live.PlatformError("no boot id")

    monkeypatch.setattr(live.adapter, "boot_id", unknown)
    path = live.register(lay, "inv-x")
    assert "boot \nnamespace \n" in Path(path).read_text()
    who = live.beat_identity(lay, "inv-x")
    assert who is not None and (who.boot, who.namespace) == ("", "")
