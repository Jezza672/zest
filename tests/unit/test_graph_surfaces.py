"""The plan, `--help` for a task with dependencies, and failure chains."""

import io
import subprocess
import sys
import textwrap
from pathlib import Path

from zest.core import decide, ir
from zest.core.encoding import encode
from zest.core.ir import Each, Link, ParamSlot, TaskSpec
from zest.exec.protocol import ErrorInfo
from zest.frontend.settings import Settings
from zest.session.loading import Project, Zestfiles
from zest.surfaces import reports
from zest.surfaces.console import Console


def spec(name, params=(), links=()):
    return TaskSpec(
        id=ir.task_id(name), full_path=name, locator=ir.Locator("/z", "m", name), kind=ir.Kind.TASK, flags=ir.Flag(0),
        name=name, params=tuple(params), links=tuple(links),
    )  # fmt: skip


def value(name, default=None):
    return ParamSlot(name, ir.Role.VALUE, "str", None if default is None else encode(default))


def test_plan_shows_counts_and_unknown_counts():
    text = reports.plan(
        [
            ("prove", "3", "run", "not cached"),
            ("prove2", "?", "run", "not cached"),
            ("one", "1", "run", "x"),
        ]
    )
    lines = [" ".join(line.split()) for line in text.splitlines()]
    assert lines[0].startswith("prove × 3 run")
    assert lines[1].startswith("prove2 × ? run")
    assert lines[2].startswith("one run")


def test_the_flag_help_lists_where_and_plan():
    text = reports.usage()
    assert "--where" in text and "--plan" in text


def zest(project, *args):
    exe = Path(sys.executable).with_name("zest")
    return subprocess.run(
        [str(exe), *args],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_help_lists_parameters_with_the_tasks_they_come_from(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            from zest import needs

            def design_files(top: str): pass
            def synth(top: str, width: int = 32, srcs=needs(design_files)): pass
            def check_timing(netlist=needs(synth)): pass
            """
        )
    )
    done = zest(tmp_path, "check_timing", "--help")
    assert done.returncode == 0, done.stderr
    rows = {line.split()[0]: line for line in done.stdout.splitlines() if " = " in line}
    assert rows["top"].rstrip().endswith("(via synth, design_files)")
    assert rows["width"].rstrip().endswith("(via synth)")
    assert "  needs: synth \u2190 design_files\n" in done.stdout


def test_help_names_the_branches_of_a_choice_and_the_task_an_each_takes_values_from(
    tmp_path,
):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            from zest import choose, each, needs

            def fpga_flow(): pass
            def asic_flow(): pass
            def props(): return [1, 2]
            def sim(seed: int): pass
            def top(
                a=needs(choose("target", fpga=fpga_flow, asic=asic_flow)),
                b=needs(sim, seed=each(props)),
            ): pass
            """
        )
    )
    done = zest(tmp_path, "top", "--help")
    assert done.returncode == 0, done.stderr
    rows = {line.split()[0]: line for line in done.stdout.splitlines() if " = " in line}
    assert "fpga|asic" in rows["target"] and "required" in rows["target"]
    assert "required" in rows["seed"]
    needs_line = next(line for line in done.stdout.splitlines() if "needs:" in line)
    for name in ("fpga_flow", "asic_flow", "sim", "props"):
        assert name in needs_line


class Utf8(io.StringIO):
    encoding = "utf-8"


def test_a_failure_prints_the_chain_and_the_rerun_command():
    err = Utf8()
    Console(out=io.StringIO(), err=err).failure(
        "final → middle → broken (x=1)",
        ErrorInfo("TaskFailed", "why", "", True),
        "zest broken x=1",
    )
    assert err.getvalue() == "final → middle → broken (x=1) failed: why\n  rerun with: zest broken x=1\n"


def test_the_chain_uses_plain_arrows_when_the_terminal_cant_show_them():
    class Narrow(io.StringIO):
        encoding = "ascii"

    err = Narrow()
    Console(out=io.StringIO(), err=err).failure("a → b", ErrorInfo("TaskFailed", "why", "", True), "zest b")
    assert err.getvalue().startswith("a -> b failed: why")


# plan rows -----------------------------------------------------------------------------------------------


def plan_rows(specs, requested, raw=None, flags=None):
    from zest.core.expand import Expander
    from zest.session.graphing import Evaluation
    from zest.session.planning import SUMMARY_CHANGES, Forecast
    from zest.session.planning import plan_rows as rows_of

    flags = flags or {}
    specs = [s._replace(flags=flags.get(s.name, 0)) for s in specs]
    table = {s.id: s for s in specs}

    class Ask:
        def convert(self, task, name, raw):
            return encode(raw)

        def each(self, callback, assignment):
            return [encode(v) for v in range(3)]

    graph = Expander(table, raw or {}, Ask())([ir.task_id(r) for r in requested])
    zestfiles = Zestfiles(
        Project("/z", "/z", "/z"),
        None,  # ty: ignore[invalid-argument-type]
        {},
        {"/z": {s.name: s for s in specs}},
        {},
        Settings("/z", {}, {}),
    )
    forecasts = {}
    for r in graph.order:
        task = zestfiles.specs[graph.runs[r].task]
        facts = decide.RunFacts(kind=task.kind, flags=task.flags, pending=graph.pending_run([r]))
        forecasts[r] = Forecast(decide.action_for(facts))
    return rows_of(zestfiles, graph, Evaluation(), forecasts, SUMMARY_CHANGES)


def needs_slot(name):
    return ParamSlot(name, ir.Role.NEEDS, "", None, True, False)


def test_plan_shows_the_count_of_a_list_and_a_question_mark_for_a_task_result():
    prove = spec("prove", [value("prop")])
    props = spec("props")
    listed = spec(
        "listed",
        [needs_slot("r")],
        [Link("r", prove.id, each=(Each("prop", ir.EachKind.CALLBACK, callback="cb"),))],
    )
    deferred = spec(
        "deferred",
        [needs_slot("r")],
        [Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))],
    )
    rows = plan_rows([prove, props, listed, deferred], ["listed"])
    assert [(n, c) for n, c, _, _ in rows] == [("prove", "3"), ("listed", "1")]
    rows = plan_rows([prove, props, listed, deferred], ["deferred"])
    assert [(n, c) for n, c, _, _ in rows] == [
        ("props", "1"),
        ("prove", "?"),
        ("deferred", "1"),
    ]


def test_a_cached_task_with_nothing_pending_is_not_unknown():
    rows = plan_rows([spec("a")], ["a"], flags={"a": ir.Flag.CACHED})
    assert rows == [("a", "1", "run", "no entry yet")]


def test_a_cached_task_that_waits_for_a_run_is_unknown_and_names_it():
    gen = spec("gen")
    use = spec("use", [needs_slot("g")], [Link("g", gen.id)])
    rows = plan_rows([gen, use], ["use"], flags={"use": ir.Flag.CACHED})
    assert rows[0][:3] == ("gen", "1", "run")
    assert rows[1] == (
        "use",
        "1",
        "unknown",
        "its inputs depend on `gen`, which hasn't run yet",
    )
