"""The scheduler's handling of claims: taking them on the I/O pool, waiting, deciding again and giving them back."""

import pickle
import threading
from collections import Counter
from typing import NamedTuple

import pytest

from zest.core import ir
from zest.core.encoding import encode
from zest.core.expand import Expander
from zest.core.ir import Each, EachKind, Link, ParamSlot, TaskSpec
from zest.core.resources import Capacity, Demand
from zest.exec import protocol, scheduler
from zest.exec.executors.base import End, Handle
from zest.exec.protocol import ResultEnvelope, WorkItem
from zest.state import claims, live, logs

NO_FLAGS = ir.Flag(0)


def spec(name, params=()):
    return TaskSpec(
        id=ir.task_id(name),
        full_path=name,
        locator=ir.Locator("/z", "m", name),
        kind=ir.Kind.TASK,
        flags=NO_FLAGS,
        name=name,
        params=tuple(params),
        links=(),
    )


def value(name):
    return ParamSlot(name, ir.Role.VALUE, "", None, True, True)


class Ask:
    def convert(self, task, name, raw):
        return encode(raw)

    def each(self, callback, assignment):
        return []


HOLDER = claims.Holder("inv-other", "run-x", "", (), live.Identity("b", "n", 1, 1, "inv-other"))


class Executor:
    """Reports every item as finished at once; `outcome` is what it reports, `name` what it is called."""

    def __init__(self, name="local", outcome=None, capacity=None):
        self.capacity = capacity or Capacity({"cpus": 1})
        self.name = name
        self.outcome = outcome
        self.started: list[WorkItem] = []
        self._ended: list[End] = []
        self.cancelled = 0

    def start(self, item, amounts):
        self.started.append(item)
        handle = Handle(len(self.started), item)
        outcome = self.outcome(item, len(self.started)) if self.outcome else "done"
        if isinstance(outcome, ResultEnvelope) or outcome is None:
            envelope = outcome
        else:
            envelope = ResultEnvelope(item.run, protocol.Status.OK, value=pickle.dumps(outcome))
        self._ended.append(End(handle, envelope))
        return handle

    def poll(self, timeout):
        ended, self._ended = self._ended, []
        return ended

    def cancel(self, handle):
        self.cancelled += 1

    def close(self):
        pass


class Planner:
    """Answers from `answers`: a list per task of what `plan` returns in turn, the last repeating.

    `claim_for` maps a task name to a function that makes its `Claim`; a task not in it claims nothing.
    """

    def __init__(self, graph, table, answers, claim_for):
        self.graph = graph
        self.table = table
        self.answers = answers
        self.claim_for = claim_for
        self.plans = Counter()
        self.holding: list[bool] = []
        self.items: list[scheduler.Start] = []

    def _name(self, run_id):
        return self.table[self.graph.runs[run_id].task].name

    def plan(self, run_id, results, holding=False):
        name = self._name(run_id)
        self.holding.append(holding)
        turn = self.plans[name]
        self.plans[name] += 1
        options = self.answers.get(name, [scheduler.Start()])
        answer = options[min(turn, len(options) - 1)]
        if isinstance(answer, scheduler.UpToDate):
            return answer._replace(envelope=answer.envelope._replace(run=run_id))
        return answer

    def claim(self, run_id, results):
        make = self.claim_for.get(self._name(run_id))
        return make(run_id) if make else None

    def demand(self, run_id):
        return Demand({"cpus": 1}, {})

    def typical_duration(self, run_id):
        return 0.0

    def item(self, run_id, results, start):
        self.items.append(start)
        return WorkItem(
            "i", run_id, protocol.TaskRef("", ir.Locator("", "", ""), ()), self.log_path(run_id), claims=start.claims
        )

    def log_path(self, run_id):
        return "/nonexistent/log"


class Growth:
    def fan_out(self, node, results):
        return {}

    def check_added(self, runs):
        return None

    def check_source(self, run_id, envelope):
        return None


class Events:
    def __init__(self):
        self.waiting_for: list[tuple[str, claims.Holder]] = []
        self.records: list[tuple[str, logs.LogRecord]] = []
        self.finished_runs: list[str] = []
        self.failures: list[str] = []
        self.started_runs: list[str] = []

    def waiting(self, run_id, holder):
        self.waiting_for.append((run_id, holder))

    def started(self, run_id, terminal):
        self.started_runs.append(run_id)

    def record(self, run_id, record):
        self.records.append((run_id, record))

    def finished(self, run_id, envelope):
        self.finished_runs.append(run_id)

    def failed(self, run_id, error):
        self.failures.append(error.message)


class Gate:
    """Claims for one task, kept in `log`: what was taken and released, and what the next `take` answers."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.taken = 0
        self.released: list[tuple[claims.ClaimRef, ...]] = []
        self.released_unstarted: list[tuple[claims.ClaimRef, ...]] = []

    def __call__(self, run_id):
        ref = claims.ClaimRef(claims.Kind.PATH, f"/out/{run_id}", f"id-{run_id}", "g")

        def take(previous=()):
            self.taken += 1
            outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
            if isinstance(outcome, Exception):
                raise outcome
            if callable(outcome):
                outcome = outcome()
            return claims.Taken((ref,)) if outcome == "taken" else claims.Held(outcome)

        return scheduler.Claim(
            take,
            lambda refs: self.released.append(tuple(refs)),
            lambda refs: self.released_unstarted.append(tuple(refs)),
        )


class Ran(NamedTuple):
    summary: scheduler.Summary
    executor: Executor
    planner: Planner
    events: Events
    graph: object


def run(specs, requested, answers=None, claim_for=None, executor=None, **kwargs):
    table = {s.id: s for s in specs}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id(r) for r in requested])
    executor = executor or Executor()
    planner = Planner(graph, table, answers or {}, claim_for or {})
    events = Events()
    sched = scheduler.Scheduler(graph, table, expander, [executor], planner, Growth(), events, **kwargs)
    summary = sched.run()
    return Ran(summary, executor, planner, events, graph)


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    monkeypatch.setattr(scheduler, "CLAIM_RETRY_FIRST", 0.01)
    monkeypatch.setattr(scheduler, "CLAIM_RETRY_LAST", 0.02)


def the_only_run(graph):
    (run_id,) = graph.runs
    return run_id


def test_a_run_takes_its_claims_before_it_starts_and_its_item_carries_them():
    gate = Gate(["taken"])
    ran = run([spec("a")], ["a"], claim_for={"a": gate})
    assert gate.taken == 1
    (item,) = ran.executor.started
    assert [r.text for r in item.claims] == [f"/out/{the_only_run(ran.graph)}"]
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]


def test_the_job_gives_the_claims_back_so_the_scheduler_does_not():
    gate = Gate(["taken"])
    run([spec("a")], ["a"], claim_for={"a": gate})
    assert gate.released == []


def test_a_run_that_writes_nothing_takes_no_claims():
    ran = run([spec("a")], ["a"])
    assert len(ran.executor.started) == 1
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]


def test_an_up_to_date_run_takes_no_claims():
    gate = Gate(["taken"])
    envelope = ResultEnvelope("", protocol.Status.OK, restored=True)
    ran = run([spec("a")], ["a"], answers={"a": [scheduler.UpToDate(envelope)]}, claim_for={"a": gate})
    assert gate.taken == 0
    assert ran.executor.started == []
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]


def test_a_run_waits_while_a_claim_is_held_and_runs_once_it_is_free():
    gate = Gate([HOLDER, HOLDER, "taken"])
    ran = run([spec("a")], ["a"], claim_for={"a": gate})
    assert gate.taken == 3
    assert ran.events.waiting_for == [(the_only_run(ran.graph), HOLDER)]  # said once, not at every look
    assert len(ran.executor.started) == 1
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]


def test_a_run_is_decided_again_after_each_wait_so_a_stored_result_is_restored():
    gate = Gate([HOLDER, "taken"])
    stored = ResultEnvelope("", protocol.Status.OK, restored=True, entry="e")
    answers = {"a": [scheduler.Start(), scheduler.UpToDate(stored)]}
    ran = run([spec("a")], ["a"], answers=answers, claim_for={"a": gate})
    assert ran.planner.plans["a"] == 2
    assert ran.executor.started == []  # the holder's result was found, so nothing runs here
    assert ran.events.finished_runs == [the_only_run(ran.graph)]
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]


def test_a_run_that_holds_its_claims_is_decided_once_more_and_gives_them_back_when_it_is_up_to_date():
    gate = Gate(["taken"])
    stored = ResultEnvelope("", protocol.Status.OK, restored=True, entry="e")
    answers = {"a": [scheduler.Start(), scheduler.UpToDate(stored)]}
    ran = run([spec("a")], ["a"], answers=answers, claim_for={"a": gate})
    assert ran.planner.plans["a"] == 2
    assert ran.executor.started == []
    assert len(gate.released) == 1
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]


def test_the_scheduler_goes_on_with_other_runs_while_one_waits():
    held = Gate([HOLDER, HOLDER, HOLDER, "taken"])
    other_started_while_waiting = []

    def check(item, count):
        other_started_while_waiting.append(held.taken)
        return "done"

    executor = Executor(outcome=check)
    ran = run([spec("slow"), spec("quick")], ["slow", "quick"], claim_for={"slow": held}, executor=executor)
    assert len(ran.executor.started) == 2
    assert other_started_while_waiting[0] < 4  # quick started before slow had its claim
    assert set(ran.summary.status.values()) == {scheduler.RunStatus.DONE}


def test_a_waiting_run_shows_what_the_holder_writes(tmp_path):
    log = tmp_path / "holder.log"
    writer = logs.LogWriter(str(log))
    writer.write(logs.LogKind.STDOUT, b"from the holder\n")
    writer.close()
    holder = HOLDER._replace(log=str(log))
    gate = Gate([holder, holder, "taken"])
    ran = run([spec("a")], ["a"], claim_for={"a": gate})
    shown = [(r, rec.data) for r, rec in ran.events.records]
    assert shown == [(the_only_run(ran.graph), b"from the holder\n")]


def test_a_claim_that_cannot_be_taken_fails_the_run_and_says_what_to_do():
    gate = Gate([OSError("disk full")])
    ran = run([spec("a")], ["a"], claim_for={"a": gate})
    assert ran.executor.started == []
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.FAILED]
    assert "disk full" in ran.events.failures[0]


def test_a_run_that_cannot_work_out_its_claims_fails():
    def broken(run_id):
        raise OSError("no such directory")

    ran = run([spec("a")], ["a"], claim_for={"a": broken})
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.FAILED]


def test_claims_are_given_back_when_a_worker_ends_without_a_result():
    gate = Gate(["taken"])
    ran = run([spec("a")], ["a"], claim_for={"a": gate}, executor=Executor(outcome=lambda i, n: None))
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.FAILED]
    assert len(gate.released) == 1


def test_a_farm_job_that_ended_without_a_result_keeps_the_claims_it_made_its_own_until_they_expire():
    gate = Gate(["taken"])
    farm = Executor(name="farm", outcome=lambda i, n: None)
    run([spec("a")], ["a"], claim_for={"a": gate}, executor=farm)
    assert gate.released == []


def test_a_farm_job_that_ended_without_a_result_gives_back_the_claims_no_job_made_its_own():
    """A job that never started leaves its claims naming the live invocation, which would block it for ever."""
    gate = Gate(["taken"])
    farm = Executor(name="farm", outcome=lambda i, n: None)
    run([spec("a")], ["a"], claim_for={"a": gate}, executor=farm)
    assert len(gate.released_unstarted) == 1


def test_a_run_whose_claims_were_taken_over_is_decided_again():
    gate = Gate(["taken", HOLDER, "taken"])
    lost = ResultEnvelope("", protocol.Status.CANCELLED)

    def outcome(item, count):
        return lost._replace(run=item.run) if count == 1 else "done"

    ran = run([spec("a")], ["a"], claim_for={"a": gate}, executor=Executor(outcome=outcome))
    assert len(ran.executor.started) == 2  # started, lost its claims, waited, started again
    assert gate.taken == 3
    assert len(gate.released) == 1  # what the first start held is let go
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]
    assert ran.events.failures == []


def test_a_restore_takes_its_claims_first_and_gives_them_back_when_it_is_done():
    gate = Gate(["taken"])
    order = []
    done = ResultEnvelope("", protocol.Status.OK, restored=True)

    def restoring():
        order.append(("restore", gate.taken, len(gate.released)))
        return done._replace(run=next(iter(graph_holder)))

    graph_holder = []
    table = {s.id: s for s in [spec("a")]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("a")])
    graph_holder.extend(graph.runs)
    planner = Planner(graph, table, {"a": [scheduler.Restore(restoring)]}, {"a": gate})
    events = Events()
    summary = scheduler.Scheduler(graph, table, expander, [Executor()], planner, Growth(), events).run()
    assert order == [("restore", 1, 0)]  # the claims were held while it ran
    assert len(gate.released) == 1  # and are given back after
    assert list(summary.status.values()) == [scheduler.RunStatus.DONE]


def test_runs_whose_claims_are_being_taken_keep_the_room_they_were_given():
    """With room for one run, the second run's claims aren't asked for while the first run's are being taken."""
    release = threading.Event()
    asked = []

    def make(run_id):
        def take(previous=()):
            asked.append(run_id)
            release.wait(5)
            return claims.Taken((claims.ClaimRef(claims.Kind.PATH, f"/o/{run_id}", run_id, "g"),))

        return scheduler.Claim(take, lambda refs: None, lambda refs: None)

    each = (Each("n", EachKind.LIST, tuple(encode(i) for i in range(2))),)
    consumer = spec("c", [ParamSlot("runs", ir.Role.NEEDS, "", None, True, False)])
    consumer = consumer._replace(links=(Link("runs", ir.task_id("p"), each=each),))
    table = {s.id: s for s in [spec("p", [value("n")]), consumer]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("c")])
    planner = Planner(graph, table, {}, {"p": make})
    executor = Executor()
    sched = scheduler.Scheduler(graph, table, expander, [executor], planner, Growth(), Events())
    asked_before_release = []

    def free():
        asked_before_release.append(len(asked))
        release.set()

    timer = threading.Timer(0.5, free)
    timer.start()
    try:
        summary = sched.run()
    finally:
        timer.cancel()
    assert asked_before_release == [1]  # the second run's claims were asked for only after the first run's came
    assert len(asked) == 2
    assert [i.run for i in executor.started][:1] == [asked[0]]
    assert set(summary.status.values()) == {scheduler.RunStatus.DONE}


def test_claims_that_are_held_when_the_scheduler_is_stopped_are_given_back():
    gate = Gate(["taken"])
    boom = RuntimeError("stop")

    class Failing(Events):
        def started(self, run_id, terminal):
            raise boom

    table = {s.id: s for s in [spec("a")]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("a")])
    planner = Planner(graph, table, {}, {"a": gate})
    sched = scheduler.Scheduler(graph, table, expander, [Executor()], planner, Growth(), Failing())
    with pytest.raises(RuntimeError):
        sched.run()
    assert len(gate.released) == 1


def test_the_planner_is_told_whether_the_run_holds_its_claims():
    gate = Gate(["taken"])
    answers = {"a": [scheduler.Start(), scheduler.Start()]}
    ran = run([spec("a")], ["a"], answers=answers, claim_for={"a": gate})
    assert ran.planner.holding == [False, True]


def test_a_run_whose_restoration_found_nothing_is_decided_again_after_its_claims_were_taken_over():
    gate = Gate(["taken", "taken", "taken"])
    lost = ResultEnvelope("", protocol.Status.CANCELLED)

    def outcome(item, count):
        return lost._replace(run=item.run) if count == 1 else "done"

    restore = scheduler.Restore(lambda: scheduler.Start())
    answers = {"a": [restore, restore, scheduler.Start()]}
    ran = run([spec("a")], ["a"], answers=answers, claim_for={"a": gate}, executor=Executor(outcome=outcome))
    assert ran.planner.plans["a"] > 2  # the answer of the failed restoration isn't used a second time
    assert list(ran.summary.status.values()) == [scheduler.RunStatus.DONE]


def test_the_last_lines_the_holder_wrote_are_shown_when_the_claim_is_taken(tmp_path):
    log = tmp_path / "holder.log"
    holder = HOLDER._replace(log=str(log))

    def holder_writes_its_last_lines_and_ends():
        writer = logs.LogWriter(str(log))
        writer.write(logs.LogKind.STDOUT, b"the last line\n")
        writer.close()
        return "taken"

    gate = Gate([holder, holder_writes_its_last_lines_and_ends])
    ran = run([spec("a")], ["a"], claim_for={"a": gate})
    assert [rec.data for _, rec in ran.events.records] == [b"the last line\n"]


class Interrupting(Executor):
    """An executor whose poll raises Ctrl-C once something has started."""

    def poll(self, timeout):
        raise KeyboardInterrupt


def interrupted_with_restores(count, farm=False):
    """Run `count` restoring runs, each with claims, and one run that is started when Ctrl-C arrives."""
    steps: list[str] = []
    gates = {}
    answers = {}
    names = [f"r{i}" for i in range(count)]
    for name in names:
        gate = Gate(["taken"])
        gates[name] = gate

        def job(name=name, gate=gate):
            threading.Event().wait(0.3)
            steps.append(f"{name} ended")
            return ResultEnvelope("", protocol.Status.OK, restored=True)

        orig = gate.released

        class Recording(list):
            def append(self, item, name=name):
                steps.append(f"{name} released")
                super().append(item)

        gate.released = Recording(orig)
        answers[name] = [scheduler.Restore(job)]
    specs = [spec(n) for n in [*names, "b"]]
    table = {s.id: s for s in specs}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id(n) for n in [*names, "b"]])
    claim_for = dict(gates)
    gate_b = Gate(["taken"])
    claim_for["b"] = gate_b
    planner = Planner(graph, table, answers, claim_for)
    executor = Interrupting(name="farm" if farm else "local")
    sched = scheduler.Scheduler(graph, table, expander, [executor], planner, Growth(), Events())
    with pytest.raises(KeyboardInterrupt):
        sched.run()
    return steps, gates, gate_b


def test_ctrl_c_gives_back_the_claims_of_a_restoration_only_after_it_has_ended():
    steps, _, _ = interrupted_with_restores(1)
    assert steps == ["r0 ended", "r0 released"]


def test_ctrl_c_gives_back_every_claim_even_when_the_pool_is_busy_with_restorations():
    steps, gates, _ = interrupted_with_restores(6)
    taken = [name for name, gate in gates.items() if gate.taken > 0]
    assert len(taken) > scheduler.IO_THREADS  # the pool was busy when Ctrl-C arrived
    assert sorted(s for s in steps if s.endswith("released")) == sorted(f"{n} released" for n in taken)
    for i in range(6):
        if f"r{i} ended" in steps:  # a restoration that hadn't started is cancelled and never ends
            assert steps.index(f"r{i} ended") < steps.index(f"r{i} released")


def test_ctrl_c_gives_back_the_claims_of_a_local_run_but_not_of_a_running_farm_job():
    _, _, local = interrupted_with_restores(0)
    assert len(local.released) == 1
    _, _, farm = interrupted_with_restores(0, farm=True)
    assert farm.released == []


def test_a_claim_that_is_taken_while_the_scheduler_is_stopped_is_given_back():
    gate = Gate(["taken"])
    done = threading.Event()
    real = gate.__call__

    def slow(run_id):
        claim = real(run_id)

        def take(previous=()):
            done.wait(5)
            return claim.take(previous)

        return claim._replace(take=take)

    class Stopping(Events):
        def started(self, run_id, terminal):
            raise KeyboardInterrupt

    table = {s.id: s for s in [spec("a"), spec("b")]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("a"), ir.task_id("b")])
    planner = Planner(graph, table, {}, {"a": slow})
    sched = scheduler.Scheduler(
        graph, table, expander, [Executor(capacity=Capacity({"cpus": 2}))], planner, Growth(), Stopping()
    )
    timer = threading.Timer(0.2, done.set)
    timer.start()
    with pytest.raises(KeyboardInterrupt):
        sched.run()
    timer.cancel()
    assert len(gate.released) == 1


def test_ctrl_c_cancels_a_local_worker_before_giving_back_the_claims_of_its_run():
    steps = []
    gate = Gate(["taken"])
    gate.released = type("Steps", (list,), {"append": lambda self, item: steps.append("release")})()

    class Cancelling(Interrupting):
        def cancel(self, handle):
            steps.append("cancel")

    table = {s.id: s for s in [spec("a")]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("a")])
    planner = Planner(graph, table, {}, {"a": gate})
    sched = scheduler.Scheduler(graph, table, expander, [Cancelling()], planner, Growth(), Events())
    with pytest.raises(KeyboardInterrupt):
        sched.run()
    assert steps == ["cancel", "release"]


def waiting_scheduler():
    table = {s.id: s for s in [spec("a")]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("a")])
    planner = Planner(graph, table, {}, {})
    return scheduler.Scheduler(graph, table, expander, [Executor()], planner, Growth(), Events()), the_only_run(graph)


def test_the_wait_between_looks_at_a_held_claim_grows_by_half_up_to_a_limit(monkeypatch):
    monkeypatch.setattr(scheduler, "CLAIM_RETRY_FIRST", 0.1)
    monkeypatch.setattr(scheduler, "CLAIM_RETRY_LAST", 0.3)
    sched, run_id = waiting_scheduler()
    delays = []
    for _ in range(5):
        sched._wait_for(run_id, HOLDER)
        delays.append(sched._waiting[run_id].delay)
    assert delays == pytest.approx([0.1, 0.15, 0.225, 0.3, 0.3])


def test_the_time_of_the_next_look_is_spread_at_random_so_invocations_do_not_try_in_step(monkeypatch):
    monkeypatch.setattr(scheduler, "CLAIM_RETRY_FIRST", 1.0)
    sched, run_id = waiting_scheduler()
    spread = []
    monkeypatch.setattr(scheduler.random, "uniform", lambda low, high: spread.append((low, high)) or low)
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: 100.0)
    sched._wait_for(run_id, HOLDER)
    assert spread == [(0.5, 1.0)]
    assert sched._waiting[run_id].due == pytest.approx(100.5)


def test_a_new_holder_with_another_log_is_followed_from_its_start_and_the_same_holder_is_not_reopened():
    sched, run_id = waiting_scheduler()
    sched._wait_for(run_id, HOLDER._replace(log="/one"))
    follower = sched._waiting[run_id].follower
    sched._wait_for(run_id, HOLDER._replace(log="/one"))
    assert sched._waiting[run_id].follower is follower
    sched._wait_for(run_id, HOLDER._replace(log="/two"))
    assert sched._waiting[run_id].follower is not follower


def test_claims_are_taken_on_the_threads_of_the_io_pool():
    names = []

    def make(run_id):
        def take(previous=()):
            names.append(threading.current_thread().name)
            return claims.Taken(())

        return scheduler.Claim(take, lambda refs: None, lambda refs: None)

    run([spec("a")], ["a"], claim_for={"a": make})
    assert names and all(name.startswith("zest-io") for name in names)


def test_a_waiting_run_that_the_holder_took_over_from_a_dead_one_passes_the_fencing_on_to_its_next_try():
    seen = []
    dead = claims.Previous(live.Identity("b", "n", 1, 1, "old.run"), b"beat")

    outcomes = [claims.Held(HOLDER, (dead,)), claims.Taken(())]

    def make(run_id):
        def take(previous=()):
            seen.append(previous)
            return outcomes.pop(0)

        return scheduler.Claim(take, lambda refs: None, lambda refs: None)

    run([spec("a")], ["a"], claim_for={"a": make})
    assert seen == [(), (dead,)]
