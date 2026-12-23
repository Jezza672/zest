"""The scheduler's handling of ordering, failures, `--keep-going` and deferred fan-outs, with a fake executor."""

import pickle
from typing import NamedTuple

import pytest

from zest.core import ir
from zest.core.encoding import encode
from zest.core.errors import UsageError
from zest.core.expand import Expander
from zest.core.ir import Each, Link, ParamSlot, TaskSpec
from zest.core.resources import Capacity, Demand
from zest.exec import protocol, scheduler
from zest.exec.executors.base import End, Handle, Process
from zest.exec.protocol import ErrorInfo, ResultEnvelope, WorkItem

NO_FLAGS = ir.Flag(0)


def spec(name, params=(), links=(), kind=ir.Kind.TASK, flags=NO_FLAGS):
    return TaskSpec(
        id=ir.task_id(name),
        full_path=name,
        locator=ir.Locator("/z", "m", name),
        kind=kind,
        flags=flags,
        name=name,
        params=tuple(params),
        links=tuple(links),
    )


def needs(name):
    return ParamSlot(name, ir.Role.NEEDS, "", None, True, False)


def value(name):
    return ParamSlot(name, ir.Role.VALUE, "", None, True, True)


class Ask:
    def convert(self, task, name, raw):
        return encode(raw)

    def each(self, callback, assignment):
        return []


class FakeExecutor:
    """Runs nothing: `outcomes` maps a task name to the result it reports, or to an ErrorInfo for a failure."""

    name = "fake"
    capacity = Capacity({"cpus": 1})

    def __init__(self, graph, table, outcomes):
        self.graph = graph
        self.table = table
        self.outcomes = outcomes
        self.started: list[str] = []
        self._ended: list[End] = []

    def start(self, item, amounts):
        name = self.table[self.graph.runs[item.run].task].name
        self.started.append(name)
        outcome = self.outcomes.get(name)
        if isinstance(outcome, ErrorInfo):
            envelope = ResultEnvelope(item.run, protocol.Status.FAILED, error=outcome)
        else:
            envelope = ResultEnvelope(item.run, protocol.Status.OK, value=pickle.dumps(outcome))
        handle = Handle(len(self.started), item)
        self._ended.append(End(handle, envelope))
        return handle

    def poll(self, timeout):
        ended, self._ended = self._ended, []
        return ended

    def cancel(self, handle):
        pass

    def close(self):
        pass


def _for_run(found, run):
    return found if isinstance(found, scheduler.Start) else found._replace(run=run)


class FakePlanner:
    """The planner interface: `cache` maps a task name to the envelope `plan` finds up to date, a function that
    restores it, or an exception `plan` raises."""

    def __init__(self, graph, table, cache, given):
        self.graph = graph
        self.table = table
        self.cache = cache
        self.given = given
        self.starts = {}

    def plan(self, run_id, results, holding=False):
        found = self.cache.get(self.table[self.graph.runs[run_id].task].name)
        if isinstance(found, Exception):
            raise found
        if callable(found):
            return scheduler.Restore(lambda: _for_run(found(), run_id))
        if found is None:
            return scheduler.Start()
        return scheduler.UpToDate(found._replace(run=run_id))

    def claim(self, run_id, results):
        return None

    def demand(self, run_id):
        return Demand({"cpus": 1}, {})

    def typical_duration(self, run_id):
        return 0.0

    def item(self, run_id, results, start):
        self.starts[self.table[self.graph.runs[run_id].task].name] = start
        self.given[self.table[self.graph.runs[run_id].task].name] = dict(results)
        return WorkItem(
            "i",
            run_id,
            protocol.TaskRef("", ir.Locator("", "", ""), ()),
            "/nonexistent/log",
        )


class FakeGrowth:
    """The graph growth interface: `source_problems` maps a source name to the message `check_source` returns,
    and `added_problem` is what `check_added` returns."""

    def __init__(self, graph, table, source_problems, added_problem):
        self.graph = graph
        self.table = table
        self.source_problems = source_problems
        self.added_problem = added_problem

    def fan_out(self, node, results):
        values = {}
        for param, producer in node.awaiting:
            data = results[producer].value
            try:
                values[param] = [encode(v) for v in pickle.loads(data)]
            except TypeError:
                raise UsageError("not a list") from None
        return values

    def check_added(self, runs):
        return self.added_problem

    def check_source(self, run_id, envelope):
        return self.source_problems.get(self.table[self.graph.runs[run_id].task].name)


class FakeEvents:
    """The event interface: `finish` maps a task name to an exception `finished` raises."""

    def __init__(self, graph, table, finish, failures, finished_runs, started_runs):
        self.graph = graph
        self.table = table
        self.finish = finish
        self.failures = failures
        self.finished_runs = finished_runs
        self.started_runs = started_runs

    def finished(self, run_id, envelope):
        name = self.table[self.graph.runs[run_id].task].name
        self.finished_runs.append(name)
        if name in self.finish:
            raise self.finish[name]

    def started(self, run_id, terminal):
        self.started_runs.append(self.table[self.graph.runs[run_id].task].name)

    def record(self, run_id, record):
        pass

    def failed(self, run_id, error):
        self.failures.append((self.table[self.graph.runs[run_id].task].name, error.message))


class Fakes:
    """The three interfaces a scheduler is given, with what they were asked kept in `failures`, `finished_runs`
    `started_runs` and `given` (the results each run's work item was built with, by task name)."""

    def __init__(
        self, graph, table, source_problems=None, added_problem=None, cache=None, finish=None, planner=FakePlanner
    ):
        self.failures: list[tuple[str, str]] = []
        self.finished_runs: list[str] = []
        self.started_runs: list[str] = []
        self.given: dict[str, dict] = {}
        self.planner = planner(graph, table, cache or {}, self.given)
        self.growth = FakeGrowth(graph, table, source_problems or {}, added_problem)
        self.events = FakeEvents(graph, table, finish or {}, self.failures, self.finished_runs, self.started_runs)

    @property
    def parts(self):
        return self.planner, self.growth, self.events


class Result(NamedTuple):
    summary: object
    executor: FakeExecutor
    hooks: Fakes
    graph: object
    names: dict


def schedule(specs, requested, outcomes, raw=None, keep_going=False, **problems):
    table = {s.id: s for s in specs}
    expander = Expander(table, raw or {}, Ask())
    graph = expander([ir.task_id(r) for r in requested])
    executor = FakeExecutor(graph, table, outcomes)
    hooks = Fakes(graph, table, **problems)
    sched = scheduler.Scheduler(graph, table, expander, [executor], *hooks.parts, keep_going=keep_going)
    summary = sched.run()
    names = {run_id: table[run.task].name for run_id, run in graph.runs.items()}
    return Result(summary, executor, hooks, graph, names)


def statuses(r):
    out = {}
    for run_id, status in r.summary.status.items():
        out.setdefault(r.names.get(run_id) or r.graph.runs[run_id].task, []).append(status)
    return out


BROKEN = ErrorInfo("TaskFailed", "the-broken-reason", "", True)


def chain():
    return [
        spec("broken"),
        spec("middle", [needs("x")], [Link("x", ir.task_id("broken"))]),
        spec("final", [needs("y")], [Link("y", ir.task_id("middle"))]),
        spec("independent"),
    ]


def test_runs_start_after_the_runs_they_depend_on():
    r = schedule(chain(), ["final"], {})
    assert r.executor.started == ["broken", "middle", "final"]
    assert set(r.summary.status.values()) == {scheduler.RunStatus.DONE}


def test_a_failure_stops_its_dependants_and_names_the_cause():
    r = schedule(chain(), ["final"], {"broken": BROKEN})
    assert r.executor.started == ["broken"]
    assert r.hooks.failures == [("broken", "the-broken-reason")]
    got = statuses(r)
    assert got == {
        "broken": [scheduler.RunStatus.FAILED],
        "middle": [scheduler.RunStatus.NOT_RUN],
        "final": [scheduler.RunStatus.NOT_RUN],
    }
    broken = next(k for k, n in r.names.items() if n == "broken")
    assert set(r.summary.cause.values()) == {broken}


def test_without_keep_going_nothing_new_starts_after_a_failure():
    r = schedule(chain(), ["final", "independent"], {"broken": BROKEN})
    assert r.executor.started == ["broken"]
    assert statuses(r)["independent"] == [scheduler.RunStatus.PENDING]


def test_keep_going_runs_independent_work_but_not_dependants():
    r = schedule(chain(), ["final", "independent"], {"broken": BROKEN}, keep_going=True)
    assert r.executor.started == ["broken", "independent"]
    assert statuses(r)["independent"] == [scheduler.RunStatus.DONE]
    assert statuses(r)["final"] == [scheduler.RunStatus.NOT_RUN]


def test_keep_going_runs_the_other_points_of_a_fan_out_and_skips_the_summary():
    sim = spec("sim", [value("seed")])
    link = Link(
        "runs",
        sim.id,
        each=(Each("seed", ir.EachKind.LIST, tuple(encode(i) for i in range(5))),),
    )
    regress = spec("regress", [needs("runs")], [link])
    r = schedule([sim, regress], ["regress"], {"sim": BROKEN}, keep_going=True)
    assert r.executor.started.count("sim") == 5 and "regress" not in r.executor.started
    assert len(r.hooks.failures) == 5
    assert statuses(r)["regress"] == [scheduler.RunStatus.NOT_RUN]


def test_a_source_that_fails_the_access_check_fails_and_its_dependants_do_not_start():
    src = spec("src", kind=ir.Kind.SOURCE)
    top = spec("top", [needs("s")], [Link("s", src.id)])
    r = schedule([src, top], ["top"], {"src": ["a.h"]}, source_problems={"src": "src lists gen/a.h, which w writes"})
    assert r.hooks.failures == [("src", "src lists gen/a.h, which w writes")]
    assert r.executor.started == ["src"]
    assert statuses(r) == {"src": [scheduler.RunStatus.FAILED], "top": [scheduler.RunStatus.NOT_RUN]}
    assert scheduler.RunStatus.FAILED in r.summary.status.values()


def test_a_source_that_passes_the_access_check_is_done():
    src = spec("src", kind=ir.Kind.SOURCE)
    top = spec("top", [needs("s")], [Link("s", src.id)])
    r = schedule([src, top], ["top"], {"src": []}, source_problems={"other": "unused"})
    assert r.executor.started == ["src", "top"] and not r.hooks.failures


def test_points_of_a_fan_out_that_fail_the_access_check_do_not_start_and_the_consumer_fails():
    r = schedule(deferred_specs(), ["top"], {"props": ["p1", "p2"]}, added_problem="two prove runs write gen/x")
    assert r.executor.started == ["props"]
    assert r.hooks.failures == [("top", "two prove runs write gen/x")]
    assert statuses(r)["top"] == [scheduler.RunStatus.FAILED]
    assert scheduler.RunStatus.FAILED in r.summary.status.values()


def deferred_specs():
    props = spec("props")
    prove = spec("prove", [value("prop")])
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    return [props, prove, spec("top", [needs("r")], [link])]


def test_a_deferred_fan_out_expands_when_its_producer_finishes():
    r = schedule(deferred_specs(), ["top"], {"props": ["p1", "p2", "p3"]})
    assert r.executor.started == ["props", "prove", "prove", "prove", "top"]
    assert set(r.summary.status.values()) == {scheduler.RunStatus.DONE}


def test_an_empty_fan_out_runs_the_consumer():
    r = schedule(deferred_specs(), ["top"], {"props": []})
    assert r.executor.started == ["props", "top"]


def test_a_failed_producer_of_a_deferred_fan_out_stops_the_consumer():
    r = schedule(deferred_specs(), ["top"], {"props": BROKEN})
    assert r.executor.started == ["props"]
    assert statuses(r)["top"] == [scheduler.RunStatus.NOT_RUN]


def test_a_failed_point_of_a_deferred_fan_out_stops_the_consumer():
    r = schedule(
        deferred_specs(),
        ["top"],
        {"props": ["a", "b"], "prove": BROKEN},
        keep_going=True,
    )
    assert r.executor.started.count("prove") == 2 and "top" not in r.executor.started
    assert statuses(r)["top"] == [scheduler.RunStatus.NOT_RUN]


def test_a_result_that_isnt_a_list_fails_the_consumer_with_the_reason():
    r = schedule(deferred_specs(), ["top"], {"props": 5})
    assert r.hooks.failures == [("top", "not a list")]
    assert statuses(r)["top"] == [scheduler.RunStatus.FAILED]


def test_a_worker_that_dies_is_a_failure():
    class Dying(FakeExecutor):
        def start(self, item, amounts):
            handle = Handle(1, item)
            self._ended.append(End(handle, None, -9, "boom"))
            return handle

    table = {s.id: s for s in [spec("a")]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("a")])
    hooks = Fakes(graph, table)
    summary = scheduler.Scheduler(graph, table, expander, [Dying(graph, table, {})], *hooks.parts).run()
    assert list(summary.status.values()) == [scheduler.RunStatus.FAILED]
    assert "killed by signal 9" in hooks.failures[0][1]


def test_a_run_whose_dependencies_are_already_done_starts_once():
    props, props2, lib = spec("props"), spec("props2"), spec("lib")
    check = spec("check", [value("x")])
    prove = spec(
        "prove",
        [value("prop"), needs("l"), needs("c")],
        [
            Link("l", lib.id),
            Link("c", check.id, each=(Each("x", ir.EachKind.TASK, target=props2.id),)),
        ],
    )
    summary = spec(
        "summary",
        [needs("p")],
        [
            Link(None, props2.id),
            Link("p", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),)),
        ],
    )
    outcomes = {"props": ["a", "b"], "props2": ["x1"]}
    r = schedule([props, props2, lib, check, prove, summary], ["summary"], outcomes)
    assert r.executor.started.count("prove") == 2
    assert r.executor.started.count("check") == 1
    assert r.executor.started[-1] == "summary"
    assert set(r.summary.status.values()) == {scheduler.RunStatus.DONE}
    assert all(r.executor.started.index("lib") < i for i, n in enumerate(r.executor.started) if n == "prove")


def test_a_deferred_node_with_two_producers_survives_one_failing_and_the_other_finishing():
    p1, p2 = spec("p1"), spec("p2")
    prove = spec("prove", [value("a"), value("b")])
    link = Link(
        "r",
        prove.id,
        each=(
            Each("a", ir.EachKind.TASK, target=p1.id),
            Each("b", ir.EachKind.TASK, target=p2.id),
        ),
    )
    top = spec("top", [needs("r")], [link])
    r = schedule(
        [p1, p2, prove, top, spec("independent")],
        ["top", "independent"],
        {"p1": BROKEN, "p2": ["x"]},
        keep_going=True,
    )
    by_name = {n: k for k, n in r.names.items()}
    assert sorted(r.executor.started) == ["independent", "p1", "p2"]
    assert r.summary.status[by_name["p2"]] == scheduler.RunStatus.DONE
    assert r.summary.status[by_name["independent"]] == scheduler.RunStatus.DONE
    assert r.summary.status[by_name["top"]] == scheduler.RunStatus.NOT_RUN
    assert r.summary.cause[by_name["top"]] == by_name["p1"]


def gated_specs(prove_links=(), prove_params=()):
    gen = spec("gen")
    props = spec("props", [needs("g")], [Link("g", gen.id)])
    prove = spec("prove", [value("prop"), *prove_params], list(prove_links))
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    return gen, props, prove, link


def test_a_new_point_that_shares_an_already_failed_run_leaves_the_consumer_not_run():
    gen, props, prove, link = gated_specs()
    top = spec("top", [needs("r")], [link])
    r = schedule(
        [gen, props, prove, top],
        ["prove", "top"],
        {"props": ["a"], "prove": BROKEN},
        raw={"prop": "a"},
        keep_going=True,
    )
    by_name = {n: k for k, n in r.names.items()}
    assert r.executor.started.count("prove") == 1
    assert r.summary.status[by_name["top"]] == scheduler.RunStatus.NOT_RUN
    assert r.summary.cause[by_name["top"]] == by_name["prove"]


def test_a_new_point_whose_dependency_already_failed_is_not_run():
    lib = spec("lib")
    gen, props, prove, link = gated_specs([Link("l", lib.id)], [needs("l")])
    top = spec("top", [needs("r")], [link])
    r = schedule(
        [lib, gen, props, prove, top],
        ["lib", "top"],
        {"props": ["a"], "lib": BROKEN},
        keep_going=True,
    )
    by_name = {n: k for k, n in r.names.items()}
    assert "prove" not in r.executor.started
    assert r.summary.status[by_name["prove"]] == scheduler.RunStatus.NOT_RUN
    assert r.summary.status[by_name["top"]] == scheduler.RunStatus.NOT_RUN
    assert r.summary.cause[by_name["top"]] == by_name["lib"]


def test_a_run_the_cache_answers_isnt_started_and_its_dependant_gets_its_result():
    hit = ResultEnvelope("", protocol.Status.OK, value=pickle.dumps("cached value"), restored=True)
    r = schedule(chain(), ["middle"], {}, cache={"broken": hit})
    assert r.executor.started == ["middle"]
    assert statuses(r) == {"broken": [scheduler.RunStatus.DONE], "middle": [scheduler.RunStatus.DONE]}
    broken = next(k for k, n in r.names.items() if n == "broken")
    assert r.summary.results[broken].value == pickle.dumps("cached value")
    assert r.hooks.given["middle"][broken].value == pickle.dumps("cached value")
    assert r.hooks.finished_runs == ["broken", "middle"]


def test_an_error_while_deciding_a_run_fails_that_run_and_keeps_the_others_results():
    r = schedule(
        chain(), ["final", "independent"], {}, keep_going=True, cache={"broken": UsageError("the cache is unreadable")}
    )
    assert r.hooks.failures == [("broken", "the cache is unreadable")]
    assert r.executor.started == ["independent"]
    got = statuses(r)
    assert got["broken"] == [scheduler.RunStatus.FAILED] and got["independent"] == [scheduler.RunStatus.DONE]
    assert got["final"] == [scheduler.RunStatus.NOT_RUN]


def test_an_error_in_the_finishing_hook_fails_an_ok_run_and_stops_its_dependants():
    r = schedule(chain(), ["final", "independent"], {}, keep_going=True, finish={"broken": UsageError("changed")})
    assert r.hooks.failures == [("broken", "changed")]
    got = statuses(r)
    assert got["broken"] == [scheduler.RunStatus.FAILED] and got["independent"] == [scheduler.RunStatus.DONE]
    assert got["middle"] == [scheduler.RunStatus.NOT_RUN]
    assert r.executor.started == ["broken", "independent"]


def test_a_restoration_runs_on_another_thread_and_its_result_stands_for_the_run():
    import threading

    threads = []

    def restoring():
        threads.append(threading.current_thread())
        return ResultEnvelope("", protocol.Status.OK, value=pickle.dumps("restored value"), restored=True)

    r = schedule(chain(), ["middle"], {}, cache={"broken": restoring})
    assert threads and threads[0] is not threading.current_thread()
    assert r.executor.started == ["middle"]
    assert statuses(r) == {"broken": [scheduler.RunStatus.DONE], "middle": [scheduler.RunStatus.DONE]}
    broken = next(k for k, n in r.names.items() if n == "broken")
    assert r.summary.results[broken].value == pickle.dumps("restored value")
    assert r.hooks.finished_runs == ["broken", "middle"]


def test_a_restoration_that_finds_nothing_to_restore_lets_the_run_run():
    r = schedule(chain(), ["middle"], {}, cache={"broken": lambda: scheduler.Start()})
    assert r.executor.started == ["broken", "middle"]
    assert set(r.summary.status.values()) == {scheduler.RunStatus.DONE}
    assert r.hooks.finished_runs == ["broken", "middle"]
    assert r.hooks.planner.starts["broken"] == scheduler.Start(replaces_entry=False)


def test_the_start_a_restoration_gives_back_reaches_the_work_item():
    r = schedule(chain(), ["middle"], {}, cache={"broken": lambda: scheduler.Start(replaces_entry=True)})
    assert r.executor.started == ["broken", "middle"]
    assert r.hooks.planner.starts["broken"] == scheduler.Start(replaces_entry=True)


def test_a_restoration_that_fails_fails_the_run_and_stops_its_dependants():
    def blocked():
        raise UsageError("a file is in the way")

    r = schedule(chain(), ["middle"], {}, cache={"broken": blocked})
    assert r.hooks.failures == [("broken", "a file is in the way")]
    assert r.executor.started == []
    assert statuses(r) == {"broken": [scheduler.RunStatus.FAILED], "middle": [scheduler.RunStatus.NOT_RUN]}


def test_restorations_dont_take_a_run_slot():
    import threading

    gate = threading.Event()
    made = []
    opened = []

    def slow():
        made.append("started")
        opened.append(gate.wait(3))
        return ResultEnvelope("", protocol.Status.OK, value=pickle.dumps(1), restored=True)

    class Release(FakeExecutor):
        def start(self, item, amounts):
            gate.set()
            return super().start(item, amounts)

    table = {s.id: s for s in chain()}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("broken"), ir.task_id("independent")])
    executor = Release(graph, table, {})
    hooks = Fakes(graph, table, cache={"broken": slow})
    summary = scheduler.Scheduler(graph, table, expander, [executor], *hooks.parts).run()
    assert made == ["started"]
    assert opened == [True], "the other run started while the restoration was still waiting"
    assert executor.started == ["independent"]
    assert set(summary.status.values()) == {scheduler.RunStatus.DONE}


def test_a_restoration_is_dispatched_while_every_run_slot_is_busy():
    import threading

    restored = threading.Event()

    def restoring():
        restored.set()
        return ResultEnvelope("", protocol.Status.OK, value=pickle.dumps(1), restored=True)

    class Busy(FakeExecutor):
        polls = 0

        def poll(self, timeout):
            self.polls += 1
            if (not restored.wait(timeout) or "waiting" not in decided) and self.polls < 200:
                return []
            return super().poll(timeout)

    table = {s.id: s for s in (spec("running"), spec("hit"), spec("waiting"))}
    expander = Expander(table, {}, Ask())
    graph = expander(list(table))
    executor = Busy(graph, table, {})
    decided = []

    class Counting(FakePlanner):
        def plan(self, run_id, results, holding=False):
            decided.append(table[graph.runs[run_id].task].name)
            return super().plan(run_id, results)

    hooks = Fakes(graph, table, cache={"hit": restoring}, planner=Counting)
    summary = scheduler.Scheduler(graph, table, expander, [executor], *hooks.parts).run()
    assert executor.polls < 200, "the restoration ran while the only slot was taken"
    assert executor.started == ["running", "waiting"]
    assert decided.count("waiting") == 2, "a run that waits for a slot is decided again just before it starts"
    assert set(summary.status.values()) == {scheduler.RunStatus.DONE}


# placement over executors, resources and ordering ---------------------------------------------------------


class PlacingExecutor:
    """Keeps each item for `lag[task]` polls (one by default), and notes how many items were running at its start."""

    def __init__(self, name, capacity, graph, table, outcomes=None, lag=None):
        self.name = name
        self.capacity = capacity
        self.graph = graph
        self.table = table
        self.outcomes = outcomes or {}
        self.lag = lag or {}
        self.started: list[str] = []
        self.running_at_start: dict[str, int] = {}
        self._pending: list[list] = []

    def start(self, item, amounts):
        name = self.table[self.graph.runs[item.run].task].name
        self.running_at_start[name] = len(self._pending)
        self.started.append(name)
        outcome = self.outcomes.get(name)
        if isinstance(outcome, ErrorInfo):
            envelope = ResultEnvelope(item.run, protocol.Status.FAILED, error=outcome)
        else:
            envelope = ResultEnvelope(item.run, protocol.Status.OK, value=pickle.dumps(outcome))
        handle = Handle(len(self.started), item)
        self._pending.append([handle, envelope, self.lag.get(name, 1)])
        return handle

    def poll(self, timeout):
        for entry in self._pending:
            entry[2] -= 1
        ended = [End(handle, envelope) for handle, envelope, left in self._pending if left <= 0]
        self._pending = [entry for entry in self._pending if entry[2] > 0]
        return ended

    def cancel(self, handle):
        pass

    def close(self):
        pass


def sized(demands, durations):
    """A planner class whose runs use `demands[task name]` and typically take `durations[task name]` seconds."""

    class Sized(FakePlanner):
        def demand(self, run_id):
            return demands.get(self.table[self.graph.runs[run_id].task].name, Demand({"cpus": 1}, {}))

        def typical_duration(self, run_id):
            return durations.get(self.table[self.graph.runs[run_id].task].name, 0.0)

    return Sized


class Placed(NamedTuple):
    summary: object
    executors: list
    hooks: Fakes


def place(specs, requested, capacities, demands=None, durations=None, outcomes=None, lag=None, keep_going=False):
    table = {s.id: s for s in specs}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id(r) for r in requested])
    executors = [
        PlacingExecutor(f"e{i}", capacity, graph, table, outcomes, lag) for i, capacity in enumerate(capacities)
    ]
    hooks = Fakes(graph, table, planner=sized(demands or {}, durations or {}))
    summary = scheduler.Scheduler(graph, table, expander, executors, *hooks.parts, keep_going=keep_going).run()
    return Placed(summary, executors, hooks)


def cpus(n, **more):
    return Demand({"cpus": n, **more}, {})


def test_a_run_goes_to_the_first_executor_with_room():
    one = Capacity({"cpus": 1})
    placed = place([spec("t1"), spec("t2"), spec("t3")], ["t1", "t2", "t3"], [one, one])
    first, second = placed.executors
    assert first.started == ["t1", "t3"] and second.started == ["t2"]
    assert set(placed.summary.status.values()) == {scheduler.RunStatus.DONE}


def test_a_run_that_doesnt_fit_the_first_executor_goes_to_the_next_one_that_has_room():
    placed = place(
        [spec("wide"), spec("narrow")],
        ["wide", "narrow"],
        [Capacity({"cpus": 2}), Capacity({"cpus": 4})],
        demands={"wide": cpus(3)},
    )
    first, second = placed.executors
    assert second.started == ["wide"] and first.started == ["narrow"]


def test_a_run_waits_when_its_amounts_exceed_what_is_left_on_every_executor():
    placed = place(
        [spec("a"), spec("b"), spec("c")],
        ["a", "b", "c"],
        [Capacity({"cpus": 4, "mem_gb": 16})],
        demands={n: cpus(1, mem_gb=8) for n in "abc"},
    )
    (only,) = placed.executors
    assert only.started == ["a", "b", "c"]
    assert only.running_at_start == {"a": 0, "b": 1, "c": 0}, "two fit in 16 GB, the third waited"


def test_an_executor_takes_no_more_runs_than_its_max_jobs():
    placed = place([spec("a"), spec("b"), spec("c")], ["a", "b", "c"], [Capacity({"cpus": 8}, max_jobs=2)])
    assert placed.executors[0].running_at_start == {"a": 0, "b": 1, "c": 0}


def test_a_run_too_large_for_every_executor_runs_alone_on_the_first_and_takes_nothing_new_until_it_started():
    placed = place(
        [spec("early"), spec("big"), spec("late")],
        ["early", "big", "late"],
        [Capacity({"cpus": 2})],
        demands={"big": cpus(8)},
        lag={"early": 3},
    )
    (only,) = placed.executors
    assert only.started == ["early", "big", "late"]
    # `late` would fit next to `early` (1 + 1 of 2 CPUs), but `big` was waiting for the executor to empty
    assert only.running_at_start == {"early": 0, "big": 0, "late": 0}
    assert set(placed.summary.status.values()) == {scheduler.RunStatus.DONE}


def test_a_run_too_large_for_every_executor_takes_all_of_the_first_executors_cpus():
    placed = place(
        [spec("big"), spec("next")], ["big", "next"], [Capacity({"cpus": 4})], demands={"big": cpus(9)}, lag={"big": 3}
    )
    (only,) = placed.executors
    assert only.started == ["big", "next"] and only.running_at_start["next"] == 0


def test_a_run_too_large_for_the_first_executor_only_goes_to_the_one_it_fits():
    placed = place([spec("wide")], ["wide"], [Capacity({"cpus": 2}), Capacity({"cpus": 8})], demands={"wide": cpus(6)})
    first, second = placed.executors
    assert first.started == [] and second.started == ["wide"]


def test_a_pool_admits_a_run_only_while_its_use_stays_within_the_limit():
    pooled = Demand({"cpus": 1, "licence": 1}, {"licence": 2})
    placed = place(
        [spec("a"), spec("b"), spec("c")],
        ["a", "b", "c"],
        [Capacity({"cpus": 8})],
        demands={"a": pooled, "b": pooled, "c": pooled},
    )
    assert placed.executors[0].running_at_start == {"a": 0, "b": 1, "c": 0}


def test_each_run_is_held_to_the_limit_of_its_own_pool_while_the_use_is_counted_together():
    holder = Demand({"cpus": 1, "licence": 5}, {"licence": 6})
    gpu = Demand({"cpus": 1, "licence": 1}, {"licence": 4})
    cpu = Demand({"cpus": 1, "licence": 1}, {"licence": 6})
    placed = place(
        [spec("hold"), spec("gpu_job"), spec("cpu_job")],
        ["hold", "gpu_job", "cpu_job"],
        [Capacity({"cpus": 8})],
        demands={"hold": holder, "gpu_job": gpu, "cpu_job": cpu},
        lag={"hold": 3},
    )
    assert placed.executors[0].started == ["hold", "cpu_job", "gpu_job"]
    assert placed.executors[0].running_at_start["cpu_job"] == 1, "6 of 6 licences, which its limit allows"
    assert placed.executors[0].running_at_start["gpu_job"] == 0, "5 + 1 is over its limit of 4, so it waited"


def test_ready_runs_start_in_the_order_of_the_work_behind_them():
    chain_specs = [
        spec("lone"),
        spec("head"),
        spec("middle", [needs("x")], [Link("x", ir.task_id("head"))]),
        spec("tail", [needs("y")], [Link("y", ir.task_id("middle"))]),
    ]
    placed = place(
        chain_specs,
        ["lone", "tail"],
        [Capacity({"cpus": 1})],
        durations={"lone": 5.0, "head": 2.0, "middle": 2.0, "tail": 2.0},
    )
    # `head` has 6 seconds behind it, `lone` has 5
    assert placed.executors[0].started == ["head", "lone", "middle", "tail"]


def test_runs_with_equal_work_behind_them_start_in_the_order_of_the_graph():
    placed = place([spec("a"), spec("b"), spec("c")], ["c", "a", "b"], [Capacity({"cpus": 1})])
    assert placed.executors[0].started == ["c", "a", "b"]


def test_without_keep_going_the_runs_already_started_finish_and_are_stored_and_no_other_starts():
    placed = place(
        [spec("bad"), spec("slow"), spec("later")],
        ["bad", "slow", "later"],
        [Capacity({"cpus": 2})],
        outcomes={"bad": BROKEN},
        lag={"slow": 3},
    )
    (only,) = placed.executors
    assert only.started == ["bad", "slow"]
    assert placed.hooks.finished_runs == ["bad", "slow"], "the run that was going finished and was taken in"
    assert placed.hooks.failures == [("bad", "the-broken-reason")]
    counts = list(placed.summary.status.values())
    assert counts.count(scheduler.RunStatus.DONE) == 1 and counts.count(scheduler.RunStatus.PENDING) == 1


def test_with_keep_going_a_failure_doesnt_stop_the_runs_that_wait_for_room():
    placed = place(
        [spec("bad"), spec("slow"), spec("later")],
        ["bad", "slow", "later"],
        [Capacity({"cpus": 2})],
        outcomes={"bad": BROKEN},
        lag={"slow": 3},
        keep_going=True,
    )
    assert placed.executors[0].started == ["bad", "slow", "later"]


def test_held_runs_start_in_the_order_of_the_work_behind_them():
    placed = place(
        [spec("first"), spec("b"), spec("c")],
        ["first", "b", "c"],
        [Capacity({"cpus": 1})],
        durations={"first": 9.0, "c": 5.0, "b": 1.0},
        lag={"first": 3},
    )
    assert placed.executors[0].started == ["first", "c", "b"]


def test_the_longest_chain_behind_a_run_counts_and_the_chains_of_its_consumers_are_not_added_up():
    specs = [
        spec("lone"),
        spec("head"),
        spec("one", [needs("x")], [Link("x", ir.task_id("head"))]),
        spec("two", [needs("x")], [Link("x", ir.task_id("head"))]),
    ]
    placed = place(
        specs, ["one", "two", "lone"], [Capacity({"cpus": 1})], durations={"lone": 5.0, "one": 3.0, "two": 3.0}
    )
    # `head` has 3 seconds behind it (the longer of its two consumers), not 6, so `lone` goes first
    assert placed.executors[0].started[:2] == ["lone", "head"]


def test_runs_that_use_no_cpus_still_start_no_more_than_the_max_jobs_of_the_executor():
    names = [f"t{i}" for i in range(8)]
    placed = place(
        [spec(n) for n in names],
        names,
        [Capacity({"cpus": 2}, max_jobs=2)],
        demands={n: cpus(0) for n in names},
        lag={n: 2 for n in names},
    )
    assert max(placed.executors[0].running_at_start.values()) == 1
    assert set(placed.summary.status.values()) == {scheduler.RunStatus.DONE}


def test_a_run_that_no_executor_has_room_for_fails_instead_of_waiting_for_ever():
    placed = place(
        [spec("fits"), spec("greedy"), spec("after", [needs("x")], [Link("x", ir.task_id("greedy"))])],
        ["fits", "after"],
        [Capacity({"cpus": 4, "gpu": 0})],
        demands={"greedy": cpus(1, gpu=1)},
        keep_going=True,
    )
    status = {
        placed.hooks.planner.table[r.task].name: placed.summary.status[i]
        for i, r in placed.hooks.planner.graph.runs.items()
    }
    assert status == {
        "fits": scheduler.RunStatus.DONE,
        "greedy": scheduler.RunStatus.FAILED,
        "after": scheduler.RunStatus.NOT_RUN,
    }
    [(name, message)] = placed.hooks.failures
    assert name == "greedy" and "`greedy` can't start: no executor has room for what it uses" in message


def test_a_run_whose_amounts_cant_be_worked_out_fails_with_the_error():
    class Broken(FakePlanner):
        def demand(self, run_id):
            raise UsageError("`t` can't work out how much `cpus` it uses: boom")

    r = schedule([spec("t")], ["t"], {}, planner=Broken)
    assert r.executor.started == []
    assert r.hooks.failures == [("t", "`t` can't work out how much `cpus` it uses: boom")]


def test_only_runs_that_execute_are_announced_as_started():
    def restoring():
        return ResultEnvelope("", protocol.Status.OK, value=pickle.dumps(1), restored=True)

    cached = ResultEnvelope("", protocol.Status.OK, value=pickle.dumps(1))
    r = schedule(
        [spec("runs"), spec("hit"), spec("restored")],
        ["runs", "hit", "restored"],
        {},
        cache={"hit": cached, "restored": restoring},
    )
    assert r.hooks.started_runs == ["runs"]
    assert r.executor.started == ["runs"]


# the executors a run may go to, and cancelling what runs --------------------------------------------------------


def test_a_run_goes_only_to_the_executors_its_demand_names_in_that_order():
    one = Capacity({"cpus": 1})
    placed = place(
        [spec("t1"), spec("t2")],
        ["t1", "t2"],
        [one, one, one],
        demands={"t1": Demand({"cpus": 1}, {}, ("e2", "e0")), "t2": Demand({"cpus": 1}, {}, ("e2", "e0"))},
    )
    first, second, third = placed.executors
    assert third.started == ["t1"] and first.started == ["t2"] and second.started == []


def test_a_run_that_has_no_room_on_its_executors_waits_instead_of_going_to_another():
    one = Capacity({"cpus": 1})
    placed = place(
        [spec("t1"), spec("t2")],
        ["t1", "t2"],
        [one, one],
        demands={"t1": Demand({"cpus": 1}, {}, ("e1",)), "t2": Demand({"cpus": 1}, {}, ("e1",))},
    )
    first, second = placed.executors
    assert first.started == [] and second.started == ["t1", "t2"]
    assert second.running_at_start == {"t1": 0, "t2": 0}


def test_a_large_run_blocks_only_the_executor_it_waits_for():
    placed = place(
        [spec("early"), spec("big"), spec("late"), spec("elsewhere")],
        ["early", "big", "late", "elsewhere"],
        [Capacity({"cpus": 2}), Capacity({"cpus": 2})],
        demands={
            "early": Demand({"cpus": 1}, {}, ("e0",)),
            "big": Demand({"cpus": 8}, {}, ("e0",)),
            "late": Demand({"cpus": 1}, {}, ("e0",)),
            "elsewhere": Demand({"cpus": 1}, {}, ("e1",)),
        },
        lag={"early": 3},
    )
    first, second = placed.executors
    assert first.started == ["early", "big", "late"] and first.running_at_start["late"] == 0
    assert second.started == ["elsewhere"] and second.running_at_start["elsewhere"] == 0


class Interrupting(PlacingExecutor):
    """Raises KeyboardInterrupt when polled once something runs, and notes the handles it was asked to cancel."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cancelled: list[Handle] = []

    def poll(self, timeout):
        raise KeyboardInterrupt

    def cancel(self, handle):
        self.cancelled.append(handle)


def test_an_interruption_cancels_every_run_that_is_executing():
    table = {s.id: s for s in [spec("a"), spec("b")]}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id("a"), ir.task_id("b")])
    executor = Interrupting("e0", Capacity({"cpus": 2}), graph, table)
    hooks = Fakes(graph, table)
    with pytest.raises(KeyboardInterrupt):
        scheduler.Scheduler(graph, table, expander, [executor], *hooks.parts).run()
    assert sorted(h.id for h in executor.cancelled) == [1, 2]


def test_the_message_for_a_job_that_ended_without_a_result_says_job():
    assert scheduler.died_message(3, "", Process.JOB) == "the job exited with status 3 before it reported a result"
    assert scheduler.died_message(-15, "", Process.JOB) == "the job was killed by signal 15"
    assert scheduler.died_message(None, "boom", Process.JOB) == (
        "the job didn't start or ended before it reported a result\nthe job's error output ended with:\nboom"
    )
