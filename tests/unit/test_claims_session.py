"""What the session does about claims: what a run claims, what `--plan` says about a claimed run, and the note a
waiting run shows (wiki Architecture §6, *Claims*)."""

from types import SimpleNamespace

import pytest

from zest.core import decide, ir
from zest.core.ir import Flag, Outputs, TaskSpec
from zest.session import planning
from zest.session.events import RunEvents
from zest.state import claims, live
from zest.state.layout import create_root


def spec(name="t", flags=Flag.CACHED, **outputs):
    return TaskSpec(
        id=ir.task_id(name),
        full_path=f"/p/Zestfile.py:{name}",
        locator=ir.Locator("/p/Zestfile.py", "m", name),
        kind=outputs.pop("kind", ir.Kind.TASK),
        flags=flags,
        name=name,
        outputs=Outputs(**outputs),
    )


class Planned(planning.Planner):
    """A planner whose outputs are given, so that no Zestfile has to be loaded."""

    def __init__(self, layout, task, outs=(), creates=(), exists=True):
        run = SimpleNamespace(task=task.id, keyed=(), assignment=(), own=())
        self.zestfiles = SimpleNamespace(
            specs={task.id: task}, files={task.locator.zestfile: SimpleNamespace(directory="/p")}
        )
        self.graph = SimpleNamespace(runs={"r": run}, order=["r"], dependants=lambda ids: ())
        self.workspace = SimpleNamespace(layout=layout, exists=exists, id="inv-1")
        self.layout = layout
        self._outputs = ir_outputs(outs, creates)
        self._observer = live.Observer(layout)
        self._prep = {}
        self.args = SimpleNamespace(value=lambda name: None, flag=lambda name: False)
        self._uncached = (-1, frozenset(), frozenset())
        self.demands = SimpleNamespace(interactive=lambda run_id: False)
        self.items = SimpleNamespace(log_path=lambda run_id: "/log")

    def outputs(self, run_id):
        return self._outputs


def ir_outputs(outs, creates):
    from zest.session.items import Outputs

    return Outputs(tuple(outs), tuple(creates), ())


@pytest.fixture
def layout(tmp_path):
    return create_root(str(tmp_path / "project"))


def wanted(planner):
    return sorted((w.kind, w.text) for w in planner.wanted("r"))


def test_a_run_claims_each_output_directory_and_each_creates_path(layout):
    planner = Planned(layout, spec(), outs=[("out", "/p/zest-out/t")], creates=[("x/y.txt", "/p/x/y.txt")])
    assert wanted(planner) == [(claims.Kind.PATH, "/p/x/y.txt"), (claims.Kind.PATH, "/p/zest-out/t")]


def test_a_modifies_pattern_is_claimed_as_written_and_a_name_without_wildcards_as_a_path(layout):
    task = spec(modifies=("rtl/**/*.sv", "top.sv"))
    assert wanted(Planned(layout, task)) == [(claims.Kind.PATH, "/p/top.sv"), (claims.Kind.PATTERN, "/p/rtl/**/*.sv")]


def test_a_source_and_a_task_that_writes_nothing_claim_no_place(layout):
    assert wanted(Planned(layout, spec(kind=ir.Kind.SOURCE))) == []
    assert wanted(Planned(layout, spec())) == []


def test_a_cached_run_that_writes_nothing_claims_its_key(layout):
    planner = Planned(layout, spec())
    planner._prep["r"] = SimpleNamespace(key=bytes.fromhex("ab" * 32))  # ty: ignore[invalid-assignment]
    claim = planner.claim("r", {})
    assert claim is not None
    taken = claim.take(())
    assert isinstance(taken, claims.Taken)
    assert [(r.kind, r.text) for r in taken.refs] == [(claims.Kind.KEY, "ab" * 32)]


def test_a_run_that_writes_nothing_and_has_no_key_claims_nothing(layout):
    assert Planned(layout, spec(flags=Flag(0))).claim("r", {}) is None


def test_the_holder_names_the_task_and_whether_a_waiting_run_would_use_its_result(layout):
    planner = Planned(layout, spec(), outs=[("out", "/p/out")])
    planner.has_key = lambda run_id: True
    claim = planner.claim("r", {})
    assert claim is not None
    taken = claim.take(())
    held = claims.take(
        layout, live.Observer(layout), [claims.Wanted(claims.Kind.PATH, "/p/out")], claims.UNKNOWN_HOLDER
    )
    assert isinstance(taken, claims.Taken) and isinstance(held, claims.Held)
    assert held.holder.task == ir.task_id("t")
    assert held.holder.shared is True


def test_a_modifies_run_reads_the_state_of_its_files_only_while_it_holds_its_claims(layout, monkeypatch):
    planner = Planned(layout, spec(modifies=("rtl/*.sv",)))
    reached = []

    class Reached(Exception):
        pass

    monkeypatch.setattr(planning, "rerun_for", lambda *a: reached.append(1) or (_ for _ in ()).throw(Reached()))
    planner.has_key = lambda run_id: True
    assert isinstance(planner.plan("r", {}, False), planning.Start)
    assert reached == []
    with pytest.raises(Reached):
        planner.plan("r", {}, True)


# --plan --------------------------------------------------------------------------------------------------


def test_plan_says_wait_for_a_pending_run_whose_output_is_claimed(layout):
    task = spec(modifies=())
    planner = Planned(layout, task, outs=[("out", "/p/out")])
    held = claims.take(
        layout,
        live.Observer(layout),
        [claims.Wanted(claims.Kind.PATH, "/p/out")],
        claims.Holder("inv-x", "run-x", "/log", (), live.identity("inv-x")),
    )
    assert isinstance(held, claims.Taken)
    planner._pending = lambda run_id, results: "run-dep"
    forecast = planner._forecast_run("r", {}, None)  # ty: ignore[invalid-argument-type]
    assert forecast.decision.action == decide.Action.WAIT
    assert forecast.decision.detail == ("inv-x",)


# the note a waiting run shows ---------------------------------------------------------------------------------


class Console:
    def __init__(self):
        self.warnings = []

    def run_started(self, *args):
        pass

    def warning(self, text):
        self.warnings.append(text)


def waiting_events(task_id="t"):
    assignment = (("jobs", SimpleNamespace(text="2")),)
    run = SimpleNamespace(task=task_id, own=(), assignment=assignment)
    graph = SimpleNamespace(runs={"r": run}, requested={"r"})
    zestfiles = SimpleNamespace(specs={task_id: SimpleNamespace(name="build")})
    console = Console()
    return RunEvents(zestfiles, graph, None, console, None, None, None, {}), console  # ty: ignore[invalid-argument-type]


def holder_with(values, task="t", shared=True):
    return claims.Holder("inv-x", "run-x", "/log", values, live.identity("inv-x"), task, shared)


def test_a_waiting_run_says_when_the_holder_ran_with_other_unkeyed_values():
    events, console = waiting_events()
    events.waiting("r", holder_with((("jobs", "4", False),)))
    assert len(console.warnings) == 1
    assert "jobs=4" in console.warnings[0]


def test_a_waiting_run_says_nothing_when_the_unkeyed_values_are_the_same():
    events, console = waiting_events()
    events.waiting("r", holder_with((("jobs", "2", False),)))
    assert console.warnings == []


def test_a_waiting_run_says_nothing_about_keyed_values():
    events, console = waiting_events()
    events.waiting("r", holder_with((("jobs", "4", True),)))
    assert console.warnings == []


@pytest.mark.parametrize(
    ("task", "shared"), [("other", True), ("t", False)], ids=["a different task", "a result that isn't shared"]
)
def test_a_waiting_run_makes_no_claim_about_using_the_result_when_it_will_not(task, shared):
    events, console = waiting_events()
    events.waiting("r", holder_with((("jobs", "4", False),), task=task, shared=shared))
    assert console.warnings == []


# several runs of one task ---------------------------------------------------------------------------------------


def combined(*decisions):
    graph = SimpleNamespace(runs={"dep": SimpleNamespace(task="t")})
    specs = {"t": SimpleNamespace(name="dep")}
    return planning._combine([planning.Forecast(d) for d in decisions], graph, specs, None)  # ty: ignore[invalid-argument-type]


WAITING = decide.Decision(decide.Action.WAIT, decide.Reason.CLAIMED, ("inv-x",))
UNKNOWN = decide.Decision(decide.Action.UNKNOWN, decide.Reason.PENDING, ("dep",))
RUNNING = decide.Decision(decide.Action.RUN, decide.Reason.NO_ENTRY)


def test_a_task_with_a_waiting_run_and_a_run_that_is_unknown_shows_the_waiting_run():
    outcome, reason = combined(UNKNOWN, WAITING)
    assert outcome == "wait"
    assert "inv-x" in reason and reason.startswith("1 of 2 runs")


def test_a_task_with_a_waiting_run_and_a_run_that_runs_shows_the_run():
    assert combined(WAITING, RUNNING)[0] == "run"
