"""Tidy-ups that overlap: each usage record is folded once, one tidy-up holds the claim, and nothing a live invocation
may reuse is removed (wiki Architecture §6, *Usage, eviction and the tidy-up*; J35)."""

import os
import sys
import time

import concurrency_workers as workers
import pytest

from zest.state import claims, entries, layout, live, restore, tidy, usage
from zest.state.claims import Kind, Wanted

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

TASKS = 4
HOLD = "4"
"""How many seconds a tidy-up that watches a heartbeat from another machine waits, which holds its claim while the
others try to take it."""


def write_records(lay: layout.Layout, count: int) -> None:
    """Write `count` usage records, each of which adds one entry of 4096 bytes."""
    tasks = tuple((f"t{n}", f"/p:t{n}") for n in range(TASKS))
    for n in range(count):
        added = (usage.Added(f"t{n % TASKS}/{n:032x}", 4096, 1.0),)
        usage.write(lay, usage.UsageRecord(f"r{n:05d}", added=added, tasks=tasks))


def check_folded_once(lay: layout.Layout, count: int) -> None:
    """Check that the totals hold `count` records, each of them once, and no record is left."""
    totals = usage.read_totals(lay)
    assert sum(t.entries for t in totals.values()) == count
    assert sum(t.size for t in totals.values()) == 4096 * count
    for n in range(TASKS):
        assert totals[f"t{n}"].entries == len(range(n, count, TASKS))
    assert usage.unfolded(lay) == [] and os.listdir(lay.sub("usage")) == [], "no record is left, claimed or not"


def foreign_beat(lay: layout.Layout) -> None:
    """Write the heartbeat of a process on another machine, which makes a tidy-up wait before it judges."""
    os.makedirs(lay.live, exist_ok=True)
    with open(os.path.join(lay.live, "elsewhere"), "w") as f:
        f.write("pid 999\nhost elsewhere\nboot other-boot\nnamespace other-ns\ncounter 0\n")


def write(path: str, written: float | None = None) -> str:
    """Write a small file, with the modification time `written` when it is given.

    Returns:
        The path.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("x")
    if written is not None:
        os.utime(path, (written, written))
    return path


def fill_trash(lay: layout.Layout) -> None:
    """Put files and a directory with files in `trash/`."""
    os.makedirs(os.path.join(lay.trash, "dir", "inner"))
    for path in ("one", "dir/two", "dir/inner/three"):
        with open(os.path.join(lay.trash, path), "w") as f:
            f.write("x")


def test_tidy_ups_started_together_fold_every_record_once(tmp_path, monkeypatch):
    monkeypatch.setenv(tidy.WAIT_VARIABLE, "0")
    lay = layout.create_root(str(tmp_path / "project"))
    count = usage.BATCH + 200
    write_records(lay, count)
    fill_trash(lay)

    done, _ = workers.run_crew([(workers.tidier, (lay.root, time.time()))] * 3)

    ran = [found for found in done if found is not None]
    assert ran, "one of them got the claim"
    assert sum(found.folded for found in ran) == count, "each record was folded by exactly one of them"
    check_folded_once(lay, count)
    assert os.listdir(lay.trash) == []
    assert os.listdir(lay.claims) == [], "the claim is given back"


@pytest.mark.slow
def test_only_the_tidy_up_that_holds_the_claim_works_and_the_others_return_none(tmp_path, monkeypatch):
    monkeypatch.setenv(tidy.WAIT_VARIABLE, HOLD)
    lay = layout.create_root(str(tmp_path / "project"))
    count = usage.BATCH + 200
    write_records(lay, count)
    fill_trash(lay)
    foreign_beat(lay)

    done, _ = workers.run_crew([(workers.tidier, (lay.root, time.time()))] * 3)

    worked = [found for found in done if found is not None]
    assert len(worked) == 1, "one holds the claim, and the others see it held"
    assert worked[0].folded == count
    check_folded_once(lay, count)
    assert os.listdir(lay.trash) == []
    assert os.listdir(lay.claims) == [], "the claim is given back"
    assert [n for n in os.listdir(lay.live) if n.startswith("tidy-")] == [], "the tidy-ups' heartbeats are removed"


@pytest.mark.slow
def test_what_a_live_invocation_may_reuse_survives_tidy_ups_and_entries_restored_meanwhile_still_restore(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(tidy.WAIT_VARIABLE, HOLD)
    lay = layout.create_root(str(tmp_path / "project"))
    location = str(tmp_path / "out")
    name = workers.store_restorable(lay.root, str(tmp_path / "src"), location)
    foreign_beat(lay)
    now = time.time()

    mine = f"{int((now - 100) * 1e9):x}-{os.getpid():x}"
    path = live.register(lay, mine)
    heartbeat = live.Heartbeat(path)
    heartbeat.start()
    observer = live.Observer(lay)
    taken = claims.take(
        lay, observer, [Wanted(Kind.PATH, "/p/live")], claims.Holder(mine, "run", "", (), live.identity(mine))
    )
    assert isinstance(taken, claims.Taken)
    crashed = f"{int((now - 300) * 1e9):x}-dead"
    process = workers.CONTEXT.Process(target=workers.stopped_invocation, args=(lay.root, crashed, "/p/dead"))
    process.start()
    process.join(30)
    assert process.exitcode == 0

    kept = {
        "run directory": write(os.path.join(lay.run_dir(mine), "spec")),
        "listing": write(os.path.join(lay.sub("state", "listings"), "newer"), now - 50),  # after the live start
        "log": write(os.path.join(lay.sub("logs"), "newer"), now - 50),
    }
    gone = {
        "run directory of a crashed invocation": write(os.path.join(lay.run_dir(crashed), "spec")),
        "listing": write(os.path.join(lay.sub("state", "listings"), "older"), now - 150),  # before the live start
        "log": write(os.path.join(lay.sub("logs"), "older"), now - 150),
    }
    live_claim = claims.claim_file(lay, Wanted(Kind.PATH, "/p/live"))
    dead_claim = claims.claim_file(lay, Wanted(Kind.PATH, "/p/dead"))
    assert os.path.exists(live_claim) and os.path.exists(dead_claim)

    try:
        done, (seen,) = workers.run_crew(
            [(workers.tidier, (lay.root, now))] * 2, [(workers.restorer, (lay.root, location))]
        )
    finally:
        heartbeat.stop()
        live.unregister(path)

    assert sum(found is not None for found in done) == 1, "one tidy-up worked while the entry was restored"
    assert seen.hits >= 1 and seen.misses == 0, "the entry restored whenever it was asked for"
    for what, found in kept.items():
        assert os.path.exists(found), f"the {what} of a live invocation is kept"
    assert os.path.exists(live_claim), "the live invocation's claim is kept"
    for what, found in gone.items():
        assert not os.path.exists(found), f"the {what} was removable, so the tidy-up did its work"
    assert not os.path.exists(dead_claim)
    found = entries.read(lay, workers.TASK_ID, workers.KEY)
    assert found is not None
    restore.restore(lay, found, "after", name, {})
    assert workers.check_location(location) == len(workers.RESTORED)
