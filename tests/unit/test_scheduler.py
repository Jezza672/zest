"""The scheduler's handling of ordering, failures, `--keep-going` and deferred fan-outs, with a fake executor."""

import pickle
from typing import NamedTuple

from zest.core import ir
from zest.core.encoding import encode
from zest.core.errors import UsageError
from zest.core.expand import Expander
from zest.core.ir import Each, Link, ParamSlot, TaskSpec
from zest.exec import protocol, scheduler
from zest.exec.executors.base import End, Handle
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

    def plan(self, run_id, results):
        found = self.cache.get(self.table[self.graph.runs[run_id].task].name)
        if isinstance(found, Exception):
            raise found
        if callable(found):
            return scheduler.Restore(lambda: _for_run(found(), run_id))
        if found is None:
            return scheduler.Start()
        return scheduler.UpToDate(found._replace(run=run_id))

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

    def __init__(self, graph, table, finish, failures, finished_runs):
        self.graph = graph
        self.table = table
        self.finish = finish
        self.failures = failures
        self.finished_runs = finished_runs

    def finished(self, run_id, envelope):
        name = self.table[self.graph.runs[run_id].task].name
        self.finished_runs.append(name)
        if name in self.finish:
            raise self.finish[name]

    def record(self, record):
        pass

    def failed(self, run_id, error):
        self.failures.append((self.table[self.graph.runs[run_id].task].name, error.message))


class Fakes:
    """The three interfaces a scheduler is given, with what they were asked kept in `failures`, `finished_runs`
    and `given` (the results each run's work item was built with, by task name)."""

    def __init__(
        self, graph, table, source_problems=None, added_problem=None, cache=None, finish=None, planner=FakePlanner
    ):
        self.failures: list[tuple[str, str]] = []
        self.finished_runs: list[str] = []
        self.given: dict[str, dict] = {}
        self.planner = planner(graph, table, cache or {}, self.given)
        self.growth = FakeGrowth(graph, table, source_problems or {}, added_problem)
        self.events = FakeEvents(graph, table, finish or {}, self.failures, self.finished_runs)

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
    sched = scheduler.Scheduler(graph, table, expander, executor, *hooks.parts, keep_going=keep_going)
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
    summary = scheduler.Scheduler(graph, table, expander, Dying(graph, table, {}), *hooks.parts).run()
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
    summary = scheduler.Scheduler(graph, table, expander, executor, *hooks.parts, max_running=1).run()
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
        def plan(self, run_id, results):
            decided.append(table[graph.runs[run_id].task].name)
            return super().plan(run_id, results)

    hooks = Fakes(graph, table, cache={"hit": restoring}, planner=Counting)
    summary = scheduler.Scheduler(graph, table, expander, executor, *hooks.parts, max_running=1).run()
    assert executor.polls < 200, "the restoration ran while the only slot was taken"
    assert executor.started == ["running", "waiting"]
    assert decided.count("waiting") == 2, "a run that waits for a slot is decided again just before it starts"
    assert set(summary.status.values()) == {scheduler.RunStatus.DONE}
