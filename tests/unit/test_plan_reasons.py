"""The words of the `--plan` table: an outcome and a reason for each outcome the decision function gives."""

import pytest

from zest.core import decide, ir
from zest.core.encoding import encode
from zest.core.expand import Expander
from zest.core.ir import Each, Link, ParamSlot, TaskSpec
from zest.frontend.settings import Settings
from zest.session.graphing import Evaluation
from zest.session.loading import Project, Zestfiles
from zest.session.planning import SUMMARY_CHANGES, Forecast, plan_rows


def spec(name, params=(), links=(), flags=0):
    return TaskSpec(
        id=ir.task_id(name), full_path=name, locator=ir.Locator("/z", "m", name), kind=ir.Kind.TASK, flags=ir.Flag(flags),
        name=name, params=tuple(params), links=tuple(links),
    )  # fmt: skip


def needs_slot(name):
    return ParamSlot(name, ir.Role.NEEDS, "", None, True, False)


def graph_of(specs, requested):
    class Ask:
        def convert(self, task, name, raw):
            return encode(raw)

        def each(self, callback, assignment):
            return [encode(v) for v in range(3)]

    table = {s.id: s for s in specs}
    graph = Expander(table, {}, Ask())([ir.task_id(r) for r in requested])
    zestfiles = Zestfiles(
        Project("/z", "/z", "/z"),
        None,  # ty: ignore[invalid-argument-type]
        {},
        {"/z": {s.name: s for s in specs}},
        {},
        Settings("/z", {}, {}),
    )
    return zestfiles, graph


def static_forecasts(zestfiles, graph):
    """The forecast of each run when nothing is known about the state: its kind, flags and what it waits for."""
    found = {}
    for r in graph.order:
        task = zestfiles.specs[graph.runs[r].task]
        found[r] = Forecast(
            decide.action_for(decide.RunFacts(kind=task.kind, flags=task.flags, pending=graph.pending_run([r])))
        )
    return found


def rows_for(specs, requested, forecast_of=None, limit=SUMMARY_CHANGES):
    """Plan rows where `forecast_of(run_id, task_name)` gives the forecast of each run."""
    zestfiles, graph = graph_of(specs, requested)
    if forecast_of is None:
        forecasts = static_forecasts(zestfiles, graph)
    else:
        forecasts = {r: forecast_of(r, zestfiles.specs[graph.runs[r].task].name) for r in graph.order}
    return plan_rows(zestfiles, graph, Evaluation(), forecasts, limit)


def decision(action, reason, detail=()):
    return decide.Decision(action, reason, detail)


def test_an_uncached_task_runs_because_it_is_not_cached():
    assert rows_for([spec("a")], ["a"]) == [("a", "1", "run", "not cached")]


def test_a_cached_task_with_no_facts_runs_because_it_has_no_entry():
    assert rows_for([spec("a", flags=ir.Flag.CACHED)], ["a"]) == [("a", "1", "run", "no entry yet")]


@pytest.mark.parametrize(
    ("action", "reason", "outcome", "words"),
    [
        (decide.Action.UP_TO_DATE, decide.Reason.UP_TO_DATE, "restored", "outputs are in place"),
        (decide.Action.RESTORE, decide.Reason.RESTORE, "restored", "put back"),
        (decide.Action.RESTORE_AFTER, decide.Reason.BEFORE_STATE, "restored", "changed before"),
        (decide.Action.SKIP, decide.Reason.AFTER_STATE, "skip", "already have its change"),
        (decide.Action.COMPLETE, decide.Reason.MIXED_STATE, "complete", "some of its files"),
        (decide.Action.STOP, decide.Reason.AMBIGUOUS_STATE, "stop", "more than one way"),
        (decide.Action.RUN, decide.Reason.NEW_CONTENT, "run", "content it hasn't seen"),
        (decide.Action.RUN, decide.Reason.AFTER_EVICTED, "run", "removed from the cache"),
        (decide.Action.RUN, decide.Reason.RERUN, "run", "--rerun"),
        (decide.Action.RUN, decide.Reason.ALWAYS, "run", "always runs"),
        (decide.Action.RUN, decide.Reason.INTERACTIVE, "run", "interactive"),
        (decide.Action.RUN, decide.Reason.DOWNSTREAM_OF_INTERACTIVE, "run", "downstream of an interactive run"),
        (decide.Action.EVALUATE, decide.Reason.SOURCE, "evaluate", "every invocation"),
    ],
)
def test_each_decision_has_an_outcome_and_a_reason(action, reason, outcome, words):
    rows = rows_for([spec("a")], ["a"], lambda r, n: Forecast(decision(action, reason)))
    assert len(rows) == 1
    _, count, shown, why = rows[0]
    assert (count, shown) == ("1", outcome)
    assert words in why


def test_an_unknown_task_names_the_run_it_waits_for():
    gen = spec("gen")
    use = spec("use", [needs_slot("g")], [Link("g", gen.id)], flags=ir.Flag.CACHED)

    def forecast_of(run_id, name):
        if name == "gen":
            return Forecast(decision(decide.Action.RUN, decide.Reason.NOT_CACHED))
        return Forecast(decision(decide.Action.UNKNOWN, decide.Reason.PENDING, (run_id_of_gen[0],)))

    zestfiles, graph = graph_of([gen, use], ["use"])
    run_id_of_gen = [r for r in graph.order if zestfiles.specs[graph.runs[r].task].name == "gen"]
    rows = plan_rows(
        zestfiles,
        graph,
        Evaluation(),
        {r: forecast_of(r, zestfiles.specs[graph.runs[r].task].name) for r in graph.order},
        SUMMARY_CHANGES,
    )
    assert rows[1] == ("use", "1", "unknown", "its inputs depend on `gen`, which hasn't run yet")


def changed(*phrases, since="since the last run with these parameters", unchanged="", last_took=0.0):
    return Forecast(decision(decide.Action.RUN, decide.Reason.NO_ENTRY), tuple(phrases), since, unchanged, last_took)


def test_a_run_that_has_to_run_names_what_changed_since_the_last_run():
    rows = rows_for([spec("a", flags=ir.Flag.CACHED)], ["a"], lambda r, n: changed("rtl/alu.sv changed"))
    assert rows == [("a", "1", "run", "rtl/alu.sv changed since the last run with these parameters")]


def test_a_run_that_has_to_run_says_how_long_the_earlier_run_took():
    rows = rows_for(
        [spec("a", flags=ir.Flag.CACHED)], ["a"], lambda r, n: changed("rtl/alu.sv changed", last_took=7440.0)
    )
    assert rows[0][3] == "rtl/alu.sv changed since the last run with these parameters (last took 2h04m)"


def test_a_summary_names_the_first_differences_and_counts_the_rest():
    phrases = [f"f{i}.txt changed" for i in range(SUMMARY_CHANGES + 2)]
    rows = rows_for([spec("a", flags=ir.Flag.CACHED)], ["a"], lambda r, n: changed(*phrases))
    assert rows[0][3] == "; ".join(phrases[:SUMMARY_CHANGES]) + "; and 2 more since the last run with these parameters"


def test_the_full_explanation_names_every_difference():
    phrases = [f"f{i}.txt changed" for i in range(SUMMARY_CHANGES + 2)]
    rows = rows_for([spec("a", flags=ir.Flag.CACHED)], ["a"], lambda r, n: changed(*phrases), limit=None)
    assert rows[0][3] == "; ".join(phrases) + " since the last run with these parameters"


def test_a_run_with_nothing_changed_says_why_it_still_runs():
    rows = rows_for([spec("a", flags=ir.Flag.CACHED)], ["a"], lambda r, n: changed(unchanged="its cache entry is gone"))
    assert rows[0][2:] == ("run", "its cache entry is gone")


def test_a_task_with_runs_that_differ_shows_the_most_urgent_and_how_many_have_it():
    prove = spec("prove", [ParamSlot("prop", ir.Role.VALUE, "str", None)], flags=ir.Flag.CACHED)
    props = spec("props")
    listed = spec(
        "listed",
        [needs_slot("r")],
        [Link("r", prove.id, each=(Each("prop", ir.EachKind.CALLBACK, callback="cb"),))],
    )
    zestfiles, graph = graph_of([prove, props, listed], ["listed"])
    runs = [r for r in graph.order if zestfiles.specs[graph.runs[r].task].name == "prove"]
    assert len(runs) == 3
    forecasts = {r: Forecast(decision(decide.Action.UP_TO_DATE, decide.Reason.UP_TO_DATE)) for r in graph.order}
    forecasts[runs[1]] = changed("parameter `prop` changed")
    rows = plan_rows(zestfiles, graph, Evaluation(), forecasts, SUMMARY_CHANGES)
    assert rows[0][:3] == ("prove", "3", "run")
    assert rows[0][3].startswith("1 of 3 runs: parameter `prop` changed")
