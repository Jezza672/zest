"""Claims on what runs write: exclusion, markers, all-or-nothing, take-over and the run's guard (J30, J31)."""

import os
import threading
import time

import pytest
from liveness_fakes import FakeClock, FakeMachine

from zest.state import claims, live
from zest.state.claims import Held, Kind, Taken, Wanted
from zest.state.layout import Layout


@pytest.fixture
def layout(tmp_path):
    lay = Layout(str(tmp_path))
    os.makedirs(lay.live)
    return lay


@pytest.fixture
def machine():
    found = FakeMachine("boot", "ns")
    found.processes.update({100: 7, 200: 7})
    return found


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def watcher(layout, machine, clock):
    return live.Observer(layout, clock=clock, machine=machine, timeout=60)


def holder(pid=100, run="run-a", invocation="inv-a", beat=None):
    return claims.Holder(
        invocation, run, f"/logs/{run}.log", (("seed", "1", True), ("jobs", "4", False)),
        live.Identity("boot", "ns", pid, 7, beat or invocation),
    )  # fmt: skip


def path(text):
    return Wanted(Kind.PATH, text)


def pattern(text):
    return Wanted(Kind.PATTERN, text)


def key(text):
    return Wanted(Kind.KEY, text)


def take(layout, watcher, wanted, who=None):
    return claims.take(layout, watcher, wanted, who or holder())


def listing(layout):
    """Every file and directory name in `claims/`, markers included."""
    found = []
    for root, _, files in os.walk(layout.claims):
        found.extend(os.path.relpath(os.path.join(root, f), layout.claims) for f in files)
    return sorted(found)


# the glob helpers -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("glob", "directory"),
    [
        ("/proj/rtl/**/*.sv", "/proj/rtl"),
        ("/proj/rtl/*.sv", "/proj/rtl"),
        ("/proj/rtl/core/a?.sv", "/proj/rtl/core"),
        ("/*.sv", "/"),
        ("/proj/a/b/c.sv?", "/proj/a/b"),
    ],
)
def test_a_pattern_starts_from_the_directory_before_its_first_wildcard(glob, directory):
    assert claims.literal_directory(glob) == directory


@pytest.mark.parametrize(
    ("glob", "name", "overlaps"),
    [
        ("/p/rtl/**/*.sv", "/p/rtl/core/a.sv", True),
        ("/p/rtl/**/*.sv", "/p/rtl/core/a.txt", True),  # it might be a directory with a match in it
        ("/p/rtl/*.sv", "/p/rtl/a.txt", False),
        ("/p/rtl/**/*.sv", "/p/rtl/core", True),  # a directory that may hold a match
        ("/p/rtl/**/*.sv", "/p/rtl", True),
        ("/p/rtl/**/*.sv", "/p", True),
        ("/p/rtl/**/*.sv", "/p/other", False),
        ("/p/rtl/*.sv", "/p/rtl/a.sv/deeper", False),  # below a file, which can't hold a match
        ("/p/rtl/*.sv", "/p/rtl/a.sv", True),
        ("/p/rtl/*.sv", "/p/rtl/core", False),  # `*` doesn't cross a directory, so nothing in core matches
        ("/p/rtl/*.sv", "/p/rtl/core/a.sv", False),
        ("/p/rtl/a?.sv", "/p/rtl/ab.sv", True),
        ("/p/rtl/a?.sv", "/p/rtl/abc.sv", False),
        ("/p/rtl/[a].sv", "/p/rtl/[a].sv", True),  # a bracket is an ordinary character
        ("/p/rtl/[a].sv", "/p/rtl/a.sv", False),
        ("/p/**", "/p/x/y/z", True),
    ],
)
def test_a_path_overlaps_a_glob_when_it_might_hold_a_file_the_glob_matches(glob, name, overlaps):
    assert claims.may_overlap(glob, name) is overlaps


# exclusion --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "excluded"),
    [
        (path("/p/out"), path("/p/out"), True),
        (path("/p/out"), path("/p/out/sub"), True),
        (path("/p/out/sub"), path("/p/out"), True),
        (path("/p/out"), path("/p/outer"), False),
        (path("/p/a"), path("/p/b"), False),
        (path("/p"), path("/q"), False),
        (key("ab"), key("ab"), True),
        (key("ab"), key("cd"), False),
        (key("ab"), path("/p"), False),
        (pattern("/p/rtl/**/*.sv"), path("/p/rtl/gen"), True),
        (pattern("/p/rtl/*.sv"), path("/p/rtl/a.txt"), False),
        (pattern("/p/rtl/**/*.sv"), path("/p"), True),
        (pattern("/p/rtl/**/*.sv"), path("/p/rtl/a.sv"), True),
        (pattern("/p/rtl/**/*.sv"), path("/p/doc"), False),
        (pattern("/p/rtl/**/*.sv"), pattern("/p/rtl/core/*.sv"), True),
        (pattern("/p/rtl/*.sv"), pattern("/p/rtl/*.svh"), True),  # the same directory is enough
        (pattern("/p/rtl/*.sv"), pattern("/p/doc/*.md"), False),
    ],
)
def test_which_claims_exclude_each_other(first, second, excluded):
    assert claims.excludes(first, second) is excluded
    assert claims.excludes(second, first) is excluded


@pytest.mark.parametrize(
    ("first", "second", "excluded"),
    [
        (path("/p/out"), path("/p/out"), True),
        (path("/p/out"), path("/p/out/sub"), True),
        (path("/p/out/sub"), path("/p/out"), True),
        (path("/p/a"), path("/p/b"), False),
        (key("ab"), key("ab"), True),
        (key("ab"), path("/p/a"), False),
        (pattern("/p/rtl/**/*.sv"), path("/p/rtl/gen"), True),
        (path("/p/rtl/gen"), pattern("/p/rtl/**/*.sv"), True),
        (pattern("/p/rtl/*.sv"), path("/p/rtl/a.txt"), False),
        (path("/p/rtl/a.txt"), pattern("/p/rtl/*.sv"), False),
        (path("/p"), pattern("/p/rtl/**/*.sv"), True),
        (pattern("/p/rtl/**/*.sv"), path("/p"), True),
        (pattern("/p/rtl/**/*.sv"), pattern("/p/rtl/core/*.sv"), True),
        (pattern("/p/rtl/core/*.sv"), pattern("/p/rtl/**/*.sv"), True),
        (pattern("/p/rtl/*.sv"), pattern("/p/doc/*.md"), False),
        (path("/p/rtl"), pattern("/p/rtl/**/*.sv"), True),
        (pattern("/p/rtl/**/*.sv"), path("/p/rtl"), True),
    ],
)
def test_the_second_run_waits_for_the_first_when_what_they_write_overlaps(layout, watcher, first, second, excluded):
    one = take(layout, watcher, [first], holder(run="one"))
    other = take(layout, watcher, [second], holder(pid=200, run="two", invocation="inv-b"))
    assert isinstance(one, Taken)
    assert isinstance(other, Held) is excluded
    if excluded:
        assert other.holder.run == "one"
        assert other.holder.invocation == "inv-a"
    else:
        assert isinstance(other, Taken)


def test_the_holder_names_the_run_its_log_and_its_values(layout, watcher):
    take(layout, watcher, [path("/p/out")], holder())
    other = take(layout, watcher, [path("/p/out/x")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(other, Held)
    assert other.holder.log == "/logs/run-a.log"
    assert other.holder.values == (("seed", "1", True), ("jobs", "4", False))
    assert other.holder.who.pid == 100


def test_a_release_lets_the_next_run_take_the_claim(layout, watcher):
    one = take(layout, watcher, [path("/p/out")])
    assert isinstance(one, Taken)
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200)), Held)
    claims.release(layout, one.refs)
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200)), Taken)


def test_a_release_leaves_nothing_behind(layout, watcher):
    wanted = [path("/p/out/a"), pattern("/p/rtl/**/*.sv"), key("abc")]
    taken = take(layout, watcher, wanted)
    assert isinstance(taken, Taken)
    assert listing(layout)
    claims.release(layout, taken.refs)
    assert listing(layout) == []


# order and markers ------------------------------------------------------------------------------------------


def test_claims_are_taken_in_sorted_order(layout, watcher):
    taken = take(layout, watcher, [path("/p/b"), key("zz"), path("/p/a"), pattern("/p/c/*.sv")])
    assert isinstance(taken, Taken)
    assert [(r.kind, r.text) for r in taken.refs] == sorted(
        [(Kind.PATH, "/p/b"), (Kind.KEY, "zz"), (Kind.PATH, "/p/a"), (Kind.PATTERN, "/p/c/*.sv")]
    )


def test_a_claim_makes_one_marker_under_each_directory_above_it(layout, watcher):
    take(layout, watcher, [path("/p/a/b")])
    markers = [name for name in listing(layout) if name.startswith("m-")]
    assert len(markers) == 3  # /p/a, /p, /
    assert len([name for name in listing(layout) if name.startswith("c-")]) == 1


def test_a_pattern_is_registered_where_it_starts_and_marked_above_that(layout, watcher):
    take(layout, watcher, [pattern("/p/rtl/**/*.sv")])
    names = listing(layout)
    assert len([n for n in names if n.startswith("p-")]) == 1
    assert len([n for n in names if n.startswith("m-")]) == 2  # /p and /


def test_a_key_claim_makes_no_markers(layout, watcher):
    take(layout, watcher, [key("abc")])
    assert [n for n in listing(layout) if not n.startswith("c-")] == []


def test_claims_of_one_run_that_nest_do_not_exclude_each_other(layout, watcher):
    taken = take(layout, watcher, [path("/p/out"), path("/p/out/sub/file.txt"), pattern("/p/out/**/*.sv")])
    assert isinstance(taken, Taken)
    assert len(taken.refs) == 3


def test_a_waiter_gives_back_what_it_took_when_a_later_claim_is_held(layout, watcher):
    held = take(layout, watcher, [path("/p/b")], holder(pid=200, run="other", invocation="inv-b"))
    assert isinstance(held, Taken)
    before = listing(layout)
    outcome = take(layout, watcher, [path("/p/a"), path("/p/b"), path("/p/c")])
    assert isinstance(outcome, Held)
    assert outcome.holder.run == "other"
    assert listing(layout) == before  # nothing of /p/a is left, and /p/c wasn't reached
    assert isinstance(take(layout, watcher, [path("/p/a")], holder(pid=200)), Taken)


def test_a_release_leaves_a_claim_that_was_taken_over(layout, watcher, machine):
    first = take(layout, watcher, [path("/p/out")])
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    claims.release(layout, first.refs)
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200, run="c")), Held)


# taking over a dead claim -----------------------------------------------------------------------------------


def test_the_claim_of_a_holder_that_is_gone_is_taken_over_at_once(layout, watcher, machine):
    first = take(layout, watcher, [path("/p/out")])
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    assert second.refs[0].id != first.refs[0].id


def test_a_dead_claim_below_what_a_run_wants_is_cleared(layout, watcher, machine):
    take(layout, watcher, [path("/p/out/sub")])
    del machine.processes[100]
    outcome = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(outcome, Taken)
    assert [n for n in listing(layout) if n.startswith("c-")] == [
        os.path.basename(claims.claim_file(layout, path("/p/out")))
    ]


def test_one_waiter_wins_the_take_over_marker(layout, machine, clock):
    first = claims.take(
        layout, live.Observer(layout, clock=clock, machine=machine, timeout=60), [path("/p/out")], holder()
    )
    assert isinstance(first, Taken)
    del machine.processes[100]
    machine.processes.update({201: 7, 202: 7, 203: 7, 204: 7, 205: 7, 206: 7})
    start = threading.Barrier(6)
    outcomes = []

    def waiter(pid):
        mine = live.Observer(layout, clock=clock, machine=machine, timeout=60)
        start.wait()
        outcomes.append(
            claims.take(layout, mine, [path("/p/out")], holder(pid=pid, run=f"r{pid}", invocation=f"i{pid}"))
        )

    threads = [threading.Thread(target=waiter, args=(pid,)) for pid in range(201, 207)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(isinstance(o, Taken) for o in outcomes) == 1
    assert sum(isinstance(o, Held) for o in outcomes) == 5
    markers = [n for n in os.listdir(layout.claims) if n.startswith("t-")]
    assert len(markers) == 1


def test_a_waiter_that_won_the_marker_and_stopped_is_replaced_after_the_timeout(layout, watcher, machine, clock):
    first = take(layout, watcher, [path("/p/out")])
    assert isinstance(first, Taken)
    del machine.processes[100]
    marker = os.path.join(layout.claims, f"t-{first.refs[0].id}-0")
    open(marker, "wb").close()  # a waiter won the marker and then stopped before replacing the claim
    other = holder(pid=200, run="b", invocation="inv-b")
    assert isinstance(take(layout, watcher, [path("/p/out")], other), Held)
    clock.advance(60)
    assert isinstance(take(layout, watcher, [path("/p/out")], other), Taken)
    assert os.path.exists(f"{marker[:-1]}1")


def test_a_claim_that_is_still_empty_counts_as_held_until_the_timeout(layout, watcher, clock):
    os.makedirs(layout.claims)
    empty = claims.claim_file(layout, path("/p/out"))
    open(empty, "wb").close()
    outcome = take(layout, watcher, [path("/p/out")], holder(pid=200))
    assert isinstance(outcome, Held)
    assert outcome.holder == claims.UNKNOWN_HOLDER
    clock.advance(60)
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200)), Taken)


def test_a_holder_on_another_machine_is_taken_over_when_its_heartbeat_has_stopped(layout, watcher, clock):
    elsewhere = claims.Holder("far", "run-f", "/log", (), live.Identity("other-boot", "ns", 1, 1, "far"))
    first = take(layout, watcher, [path("/p/out")], elsewhere)
    assert isinstance(first, Taken)
    live.register(layout, "far")
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200)), Held)
    clock.advance(59)
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200)), Held)
    clock.advance(1)
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200)), Taken)


def test_a_taken_over_claim_remembers_the_heartbeat_of_a_holder_whose_run_had_started(layout, watcher, machine):
    started = holder(run="run-a", beat="inv-a.run-a")
    live.register(layout, "inv-a.run-a")
    first = take(layout, watcher, [path("/p/out")], started)
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    (previous,) = second.refs[0].previous
    assert previous.who.beat == "inv-a.run-a"
    assert previous.seen == live.read_beat(layout, "inv-a.run-a")


def test_a_holder_that_was_only_queued_leaves_nothing_to_fence_against(layout, watcher, machine):
    first = take(layout, watcher, [path("/p/out")], holder(beat="inv-a"))
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    assert second.refs[0].previous == ()


def test_a_dead_pattern_claim_is_taken_over_at_the_first_try_and_its_heartbeat_noted(layout, watcher, machine):
    live.register(layout, "inv-a.run-a")
    first = take(layout, watcher, [pattern("/p/rtl/**/*.sv")], holder(beat="inv-a.run-a"))
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [pattern("/p/rtl/**/*.sv")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    (previous,) = second.refs[0].previous
    assert previous.who.beat == "inv-a.run-a"


def test_a_take_over_does_not_replace_a_live_claim_that_was_made_after_the_dead_one_was_judged(
    layout, watcher, machine, monkeypatch
):
    take(layout, watcher, [path("/p/out")])
    del machine.processes[100]
    newcomer = holder(pid=200, run="n", invocation="inv-n")
    file = claims.claim_file(layout, path("/p/out"))
    won = claims._win_take_over

    def newcomer_replaces_the_claim_first(*args, **kwargs):
        # the claim is replaced by a live one between the waiter judging it dead and winning its marker
        with open(file, "wb") as f:
            f.write(claims._encode(path("/p/out"), "fresh", "g", newcomer))
        return won(*args, **kwargs)

    monkeypatch.setattr(claims, "_win_take_over", newcomer_replaces_the_claim_first)
    machine.processes[300] = 7
    outcome = take(layout, watcher, [path("/p/out")], holder(pid=300, run="w", invocation="inv-w"))
    assert isinstance(outcome, Held)
    assert outcome.holder.run == "n"
    record = claims._read(file)
    assert isinstance(record, claims.Record) and record.id == "fresh"


def test_the_next_holder_keeps_its_markers_when_the_previous_holder_releases(layout, watcher, monkeypatch):
    one = take(layout, watcher, [path("/p/a/b")])
    assert isinstance(one, Taken)
    removed = claims._remove
    nxt = []

    def next_holder_arrives_as_the_claim_file_goes(target):
        removed(target)
        if os.path.basename(target).startswith("c-") and not nxt:
            nxt.append(take(layout, watcher, [path("/p/a/b")], holder(pid=200, run="b", invocation="inv-b")))

    monkeypatch.setattr(claims, "_remove", next_holder_arrives_as_the_claim_file_goes)
    claims.release(layout, one.refs)
    monkeypatch.undo()
    assert isinstance(nxt[0], Taken)
    assert len([n for n in listing(layout) if n.startswith("m-")]) == 3  # /p/a, /p and /


def test_a_take_that_fails_partway_leaves_no_claim_behind(layout, watcher, monkeypatch):
    published = claims._publish
    calls = []

    def disk_full_on_the_second(lay, wanted, claim_id):
        calls.append(wanted)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        published(lay, wanted, claim_id)

    monkeypatch.setattr(claims, "_publish", disk_full_on_the_second)
    with pytest.raises(OSError, match="No space"):
        take(layout, watcher, [path("/p/a"), path("/p/b")])
    assert listing(layout) == []


def test_empty_claim_files_have_their_own_take_over_markers(layout, watcher, clock):
    os.makedirs(layout.claims)
    for name in ("/p/a", "/p/b"):
        open(claims.claim_file(layout, path(name)), "wb").close()
    for name in ("/p/a", "/p/b"):
        assert isinstance(take(layout, watcher, [path(name)], holder(pid=200)), Held)
    clock.advance(60)
    assert isinstance(take(layout, watcher, [path("/p/a"), path("/p/b")], holder(pid=200)), Taken)


def test_a_dead_holders_heartbeat_is_kept_when_the_take_over_is_given_back(layout, watcher, machine):
    live.register(layout, "inv-a.run-a")
    first = take(layout, watcher, [path("/p/a")], holder(beat="inv-a.run-a"))
    assert isinstance(first, Taken)
    del machine.processes[100]
    machine.processes[300] = 7
    blocker = take(layout, watcher, [path("/p/b")], holder(pid=300, run="c", invocation="inv-c"))
    assert isinstance(blocker, Taken)
    waiter = holder(pid=200, run="b", invocation="inv-b")
    outcome = take(layout, watcher, [path("/p/a"), path("/p/b")], waiter)
    assert isinstance(outcome, Held)
    (previous,) = outcome.previous
    assert previous.who.beat == "inv-a.run-a"
    claims.release(layout, blocker.refs)
    again = claims.take(layout, watcher, [path("/p/a"), path("/p/b")], waiter, previous=outcome.previous)
    assert isinstance(again, Taken)
    assert [p for ref in again.refs for p in ref.previous] == [previous]


def test_a_claim_taken_over_from_a_dead_neighbour_still_notes_the_neighbours_heartbeat(layout, watcher, machine):
    live.register(layout, "inv-a.run-a")
    take(layout, watcher, [path("/p/out/sub")], holder(beat="inv-a.run-a"))
    del machine.processes[100]
    outcome = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(outcome, Taken)
    assert [p.who.beat for p in outcome.refs[0].previous] == ["inv-a.run-a"]


def test_a_failed_release_still_gives_back_the_other_claims(layout, watcher, monkeypatch):
    taken = take(layout, watcher, [path("/p/a"), path("/p/b")])
    assert isinstance(taken, Taken)
    real = claims._unpublish
    calls = []

    def fails_once(lay, wanted, claim_id):
        calls.append(wanted)
        if len(calls) == 1:
            raise OSError(5, "Input/output error")
        real(lay, wanted, claim_id)

    monkeypatch.setattr(claims, "_unpublish", fails_once)
    with pytest.raises(OSError, match="Input/output"):
        claims.release(layout, taken.refs)
    assert len(calls) == 2


def test_a_claim_that_names_the_invocation_is_released_when_only_unstarted_claims_are_asked_for(layout, watcher):
    queued = take(layout, watcher, [path("/p/a")], holder(beat="inv-a"))
    started = take(layout, watcher, [path("/p/b")], holder(run="r2", beat="inv-a.r2"))
    assert isinstance(queued, Taken) and isinstance(started, Taken)
    claims.release(layout, (*queued.refs, *started.refs), unstarted_only=True)
    assert [n for n in listing(layout) if n.startswith("c-")] == [
        os.path.basename(claims.claim_file(layout, path("/p/b")))
    ]


# asking without taking --------------------------------------------------------------------------------------


def test_asking_who_holds_a_claim_names_the_holder_and_creates_nothing(layout, watcher):
    take(layout, watcher, [path("/p/out")])
    before = listing(layout)
    found = claims.holder_of(layout, watcher, [path("/p/out/sub"), key("abc")])
    assert found is not None and found.invocation == "inv-a"
    assert claims.holder_of(layout, watcher, [path("/p/elsewhere")]) is None
    assert listing(layout) == before


def test_asking_about_a_pattern_finds_the_path_inside_it(layout, watcher):
    take(layout, watcher, [path("/p/rtl/gen")])
    found = claims.holder_of(layout, watcher, [pattern("/p/rtl/**/*.sv")])
    assert found is not None and found.run == "run-a"


def test_asking_ignores_a_holder_that_is_gone(layout, watcher, machine):
    take(layout, watcher, [path("/p/out")])
    del machine.processes[100]
    assert claims.holder_of(layout, watcher, [path("/p/out")]) is None


def test_asking_with_no_claims_directory_finds_nothing(layout, watcher):
    assert claims.holder_of(layout, watcher, [path("/p/out"), pattern("/p/**/*.sv"), key("k")]) is None


# the run's guard --------------------------------------------------------------------------------------------


@pytest.fixture
def fast_beats(monkeypatch):
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, "0.3")


def adopted(layout, watcher, wanted, on_lost=lambda: None):
    taken = take(layout, watcher, wanted)
    assert isinstance(taken, Taken)
    guard = claims.Guard(layout, taken.refs, "inv-a", "run-a")
    result = guard.adopt(on_lost)
    assert result is not None
    return guard, result


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def test_adopting_makes_the_claims_name_the_run_and_its_own_heartbeat(layout, watcher, fast_beats):
    _, result = adopted(layout, watcher, [path("/p/out")])
    try:
        other = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b"))
        assert isinstance(other, Held)
        assert other.holder.who.beat == "inv-a.run-a"
        assert other.holder.who.pid == os.getpid()
        assert other.holder.started
        assert live.read_beat(layout, "inv-a.run-a") is not None
    finally:
        result.release()
    assert live.read_beat(layout, "inv-a.run-a") is None


def test_the_guard_notices_a_claim_that_was_taken_over_and_says_so_at_every_beat(layout, watcher, fast_beats):
    lost = []
    guard, result = adopted(layout, watcher, [path("/p/out")], on_lost=lambda: lost.append(1))
    try:
        # another invocation takes the claim over, as it does when this process looks dead to it
        os.unlink(claims.claim_file(layout, path("/p/out")))
        stolen = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b"))
        assert isinstance(stolen, Taken)
        assert guard.check() is False
        assert wait_until(lambda: len(lost) >= 3)  # a process that was told once could be told too early to stop
        assert guard.lost
    finally:
        result.release()
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200, run="c")), Held)  # b still holds it


def test_a_beat_at_which_the_claims_cannot_be_read_is_skipped_and_the_heartbeat_goes_on(
    layout, watcher, fast_beats, monkeypatch
):
    guard, result = adopted(layout, watcher, [path("/p/out")])
    try:
        real = claims._read
        failing = [True]

        def read(file):
            if failing[0] and os.path.basename(file).startswith("c-"):
                raise OSError(116, "Stale file handle")
            return real(file)

        monkeypatch.setattr(claims, "_read", read)
        before = live.read_beat(layout, "inv-a.run-a")
        assert wait_until(lambda: live.read_beat(layout, "inv-a.run-a") != before)
        assert guard.lost is False
        failing[0] = False
        again = live.read_beat(layout, "inv-a.run-a")
        assert wait_until(lambda: live.read_beat(layout, "inv-a.run-a") != again)
    finally:
        result.release()


def test_a_claim_taken_over_before_the_job_starts_is_noticed_when_it_adopts(layout, watcher, machine):
    taken = take(layout, watcher, [path("/p/out")])
    assert isinstance(taken, Taken)
    del machine.processes[100]
    assert isinstance(take(layout, watcher, [path("/p/out")], holder(pid=200, run="b")), Taken)
    guard = claims.Guard(layout, taken.refs, "inv-a", "run-a")
    assert guard.adopt(lambda: None) is None
    assert guard.lost
    assert live.read_beat(layout, "inv-a.run-a") is None


def test_adopting_removes_the_heartbeat_file_when_a_claim_cannot_be_rewritten(layout, watcher, monkeypatch):
    taken = take(layout, watcher, [path("/p/out")])
    assert isinstance(taken, Taken)
    monkeypatch.setattr(claims.atomic, "write_atomic", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "full")))
    guard = claims.Guard(layout, taken.refs, "inv-a", "run-a")
    assert guard.adopt(lambda: None) is None
    assert live.read_beat(layout, "inv-a.run-a") is None
    assert claims._adopted == []


def test_the_guard_says_the_old_heartbeat_moved_once_it_changes(layout, watcher, machine):
    old = holder(run="run-old", beat="inv-old.run-old")
    old = old._replace(invocation="inv-old")
    live.register(layout, "inv-old.run-old")
    first = take(layout, watcher, [path("/p/out")], old)
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    guard = claims.Guard(layout, second.refs, "inv-b", "b")
    assert guard.previous_moved() is False
    with open(os.path.join(layout.live, "inv-old.run-old"), "wb") as f:
        f.write(b"counter 99\n")  # the old holder wasn't dead after all
    assert guard.previous_moved() is True


def test_a_removed_old_heartbeat_counts_as_moved(layout, watcher, machine):
    old = holder(run="run-old", beat="inv-old.run-old")._replace(invocation="inv-old")
    path_ = live.register(layout, "inv-old.run-old")
    first = take(layout, watcher, [path("/p/out")], old)
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    guard = claims.Guard(layout, second.refs, "inv-b", "b")
    live.unregister(path_)
    assert guard.previous_moved() is True


def test_the_guard_waits_for_the_old_run_to_stop(layout, watcher, machine, clock):
    old = holder(run="run-old", beat="inv-old.run-old")._replace(invocation="inv-old")
    first = take(layout, watcher, [path("/p/out")], old)
    assert isinstance(first, Taken)
    del machine.processes[100]
    second = take(layout, watcher, [path("/p/out")], holder(pid=200, run="b", invocation="inv-b"))
    assert isinstance(second, Taken)
    guard = claims.Guard(layout, second.refs, "inv-b", "b")
    assert guard.previous_stopped(watcher) is True
    machine.processes[100] = 7  # the old process is there again, as if it had only been cut off
    assert guard.previous_stopped(watcher) is False


def test_a_run_without_earlier_holders_has_nothing_to_discard(layout, watcher):
    taken = take(layout, watcher, [path("/p/out")])
    assert isinstance(taken, Taken)
    guard = claims.Guard(layout, taken.refs, "inv-a", "run-a")
    assert guard.previous_moved() is False
    assert guard.previous_stopped(watcher) is True


def test_abandoning_gives_back_what_the_process_holds(layout, watcher, fast_beats):
    _, result = adopted(layout, watcher, [path("/p/out")])
    claims.abandon()
    assert listing(layout) == []
    assert live.read_beat(layout, "inv-a.run-a") is None
    result.release()  # a second release does nothing


def test_a_release_that_fails_leaves_the_claim_and_does_not_raise(layout, watcher, fast_beats, monkeypatch):
    _, result = adopted(layout, watcher, [path("/p/out")])
    monkeypatch.setattr(claims, "release", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "Input/output error")))
    result.release()
    assert live.read_beat(layout, "inv-a.run-a") is None


# the sweep ------------------------------------------------------------------------------------------------------


def test_a_sweep_removes_a_dead_holders_claim_with_its_markers_and_leaves_a_live_ones(layout, watcher):
    dead = take(layout, watcher, [path("/p/a/b")], holder(pid=300, invocation="inv-dead"))
    alive = take(layout, watcher, [path("/q/c")], holder(pid=100, invocation="inv-live"))
    assert isinstance(dead, Taken) and isinstance(alive, Taken)
    before = listing(layout)
    assert len([n for n in before if n.startswith("m-")]) == 3 + 2
    assert claims.sweep(layout, watcher, 100, time.time() - 3600) >= 1
    left = listing(layout)
    assert len([n for n in left if n.startswith("c-")]) == 1
    assert len([n for n in left if n.startswith("m-")]) == 2, "the dead claim's markers went with it"
    assert os.path.exists(claims.claim_file(layout, path("/q/c")))
    assert not os.path.exists(claims.claim_file(layout, path("/p/a/b")))


def test_a_sweep_leaves_a_claim_that_was_replaced_after_it_was_read(layout, watcher, monkeypatch):
    dead = take(layout, watcher, [path("/p/a")], holder(pid=300, invocation="inv-dead"))
    assert isinstance(dead, Taken)
    real = claims._win_take_over

    def replaced_meanwhile(lay, observer, found, claim_path):
        won = real(lay, observer, found, claim_path)
        claims.release(lay, dead.refs)
        again = take(lay, watcher, [path("/p/a")], holder(pid=100, invocation="inv-new"))
        assert isinstance(again, Taken)
        return won

    monkeypatch.setattr(claims, "_win_take_over", replaced_meanwhile)
    assert claims.sweep(layout, watcher, 100, time.time() - 3600) == 0
    record = claims._read(claims.claim_file(layout, path("/p/a")))
    assert isinstance(record, claims.Record) and record.holder.invocation == "inv-new"


def test_a_sweep_stops_at_its_limit(layout, watcher):
    for i in range(3):
        assert isinstance(take(layout, watcher, [key(f"k{i}")], holder(pid=300, invocation=f"inv-{i}")), Taken)
    assert claims.sweep(layout, watcher, 2, time.time() - 3600) == 2
    assert len([n for n in listing(layout) if n.startswith("c-")]) == 1
