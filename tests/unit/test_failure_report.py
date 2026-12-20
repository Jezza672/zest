"""What the invocation reports when a run fails: the chain, the rerun command and the other tasks that couldn't run."""

from zest.core import ir
from zest.core.encoding import encode
from zest.core.expand import Expander
from zest.core.ir import Link, ParamSlot, TaskSpec
from zest.exec.protocol import ErrorInfo
from zest.session.invocation import Invocation, _Hooks
from zest.surfaces import args as argmod


def spec(name, params=(), links=()):
    return TaskSpec(
        id=ir.task_id(name), full_path=name, locator=ir.Locator("/z/Zestfile.py", "m", name), kind=ir.Kind.TASK, flags=ir.Flag(0),
        name=name, params=tuple(params), links=tuple(links),
    )  # fmt: skip


def needs(name):
    return ParamSlot(name, ir.Role.NEEDS, "", None, True, False)


def value(name, default=None):
    return ParamSlot(name, ir.Role.VALUE, "", None if default is None else encode(default))


class Ask:
    def convert(self, task, name, raw):
        return encode(raw)

    def each(self, callback, assignment):
        return []


class FakeConsole:
    def __init__(self):
        self.lines = []

    def failure(self, text, error, rerun):
        self.lines.append(("failure", text, error.message, rerun))

    def not_run(self, text):
        self.lines.append(("not run", text))


def report(specs, requested, failed, raw=None):
    table = {s.id: s for s in specs}
    graph = Expander(table, raw or {}, Ask())([ir.task_id(r) for r in requested])
    console = FakeConsole()
    inv = Invocation(argmod.parse(requested), console)  # ty: ignore[invalid-argument-type]
    inv.zestfile = "/z/Zestfile.py"
    inv._specs = {"/z/Zestfile.py": {s.name: s for s in specs}}
    hooks = _Hooks(inv, graph, {ir.task_id(r): r for r in requested})
    run_id = next(r for r, run in graph.runs.items() if table[run.task].name == failed)
    hooks.failed(run_id, ErrorInfo("TaskFailed", "why", "", True))
    return console.lines, inv


def test_the_chain_runs_from_the_requested_task_to_the_failure():
    specs = [
        spec("broken"),
        spec("middle", [needs("x")], [Link("x", ir.task_id("broken"))]),
        spec("final", [needs("y")], [Link("y", ir.task_id("middle"))]),
    ]
    lines, inv = report(specs, ["final"], "broken")
    assert lines == [("failure", "final → middle → broken", "why", "zest broken")]
    assert inv._failed


def test_the_failed_task_shows_its_values_and_the_rerun_command_gives_them():
    specs = [
        spec("broken", [value("x", 1)]),
        spec("final", [needs("y")], [Link("y", ir.task_id("broken"))]),
    ]
    lines, _ = report(specs, ["final"], "broken", {"x": "2"})
    assert lines == [("failure", "final → broken (x=2)", "why", "zest broken x=2")]


def test_the_rerun_command_includes_values_the_failed_task_only_passes_on():
    specs = [
        spec("dep2", [value("extra")]),
        spec("mid2", [needs("y")], [Link("y", ir.task_id("dep2"))]),
    ]
    lines, _ = report(specs, ["mid2"], "mid2", {"extra": "hello"})
    assert lines == [("failure", "mid2", "why", "zest mid2 extra=hello")]


def test_every_requested_task_that_couldnt_run_is_reported():
    specs = [
        spec("broken"),
        spec("left", [needs("x")], [Link("x", ir.task_id("broken"))]),
        spec("right", [needs("x")], [Link("x", ir.task_id("broken"))]),
    ]
    lines, _ = report(specs, ["left", "right"], "broken")
    assert lines == [
        ("failure", "left → broken", "why", "zest broken"),
        ("not run", "right → broken"),
    ]


def test_a_requested_task_that_fails_is_reported_alone():
    lines, _ = report([spec("a")], ["a"], "a")
    assert lines == [("failure", "a", "why", "zest a")]
