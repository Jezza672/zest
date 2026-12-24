"""The example console session at the end of docs/Zestfiles.md, and the failure message.

Covers the `zest`, `zest check_timing --help`, `zest check_timing --plan` and
`zest check_timing widht=16` examples, and "When a task fails, Zest prints the chain of tasks
that led to it and a command that reruns just the failing task". The checks are for the
essential content of each example, not its exact layout.
"""

import re
import shlex

# The doc's running example, with fake-tool standing in for the synthesis tool. design_files
# picks the files for `top` out of a static source, so that the paths it returns come from Zest.
SESSION_PROJECT = """
    from pathlib import Path
    from typing import Literal
    from zest import needs, source, parameter, modifies, include, sh, Out, TaskFailed
    from zest_testing import record

    cmodel = include("cmodel")

    rtl = source("rtl/*.sv")

    def _list_top_modules():
        return ["soc", "alu", "fpu"] + [f"mod{i:02d}" for i in range(39)]

    @parameter(choices=lambda: _list_top_modules())
    def top(name: str = "soc") -> str:
        \"\"\"Top-level module.\"\"\"
        return name

    @parameter
    def board(name: Literal["small", "large"] = "small") -> str:
        \"\"\"Target board.\"\"\"
        return name

    @source
    def design_files(top: str, files=needs(rtl)) -> list[Path]:
        \"\"\"Every source file reachable from `top`.\"\"\"
        return [f for f in files if f.stem == top]

    @source
    def tool_version() -> str:
        return sh("fake-tool version", quiet=True).out

    @needs(tool_version)
    def synth(top: str, width: int = 32, srcs=needs(design_files), *, out: Out) -> Path:
        \"\"\"Synthesise `top`. Takes about two hours.

        Runs the synthesis tool with the project's recipe.
        \"\"\"
        record("synth", top=top, width=width)
        sh(t"fake-tool write netlist.v {top}", cwd=out)
        sh("fake-tool write timing.rpt 1.0", cwd=out)
        return out / "netlist.v"

    def check_timing(netlist=needs(synth)):
        \"\"\"Fail if the synthesised design misses its timing target.\"\"\"
        record("check_timing")
        if float((netlist.parent / "timing.rpt").read_text()) < 0:
            raise TaskFailed("timing target not met")

    @modifies("rtl/**/*.sv")
    def fmt():
        \"\"\"Format all RTL in place.\"\"\"
        record("fmt")
"""

CMODEL = """
    from zest import Out
    from zest_testing import record

    def build(*, out: Out):
        \"\"\"Build the reference model.\"\"\"
        record("cmodel.build")
        (out / "model.txt").write_text("model")
"""


def _write_session_project(project):
    project.zestfile(SESSION_PROJECT)
    project.zestfile(CMODEL, dir="cmodel")
    project.write("rtl/soc.sv", "module soc; endmodule\n")
    project.write("rtl/alu.sv", "module alu; endmodule\n")


def _task_line(output: str, name: str) -> str:
    """The line of the task list for task `name`: it starts with the name."""
    for line in output.splitlines():
        if re.match(rf"\s*{re.escape(name)}(?![\w.])", line):
            return line
    raise AssertionError(f"no line for task {name!r} in:\n{output}")


def _param_line(output: str, name: str) -> str:
    """The line of `zest` or `--help` output that describes the parameter `name`."""
    for line in output.splitlines():
        if re.match(rf"\s*{re.escape(name)}\b", line):
            return line
    raise AssertionError(f"no line for parameter {name!r} in:\n{output}")


def _plan_line(output: str, name: str) -> str:
    """The line of `--plan` output for task `name`: it names the task and an action."""
    for line in output.splitlines():
        if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", line) and re.search(
            r"\b(restor\w*|run\w*|evaluat\w*)", line, re.IGNORECASE
        ):
            return line
    raise AssertionError(f"no plan line for {name!r} in:\n{output}")


def _suggests(output: str, word: str) -> bool:
    """Whether `output` contains a "did you mean `word`" suggestion (with or without `key=`)."""
    return re.search(rf"did you mean\W+(?:[\w.]+=)?{re.escape(word)}\b", output, re.IGNORECASE) is not None


def _many_choices(line: str) -> bool:
    """Whether a parameter line shows the first few choices and a count, like `soc|alu|fpu|… (42)`."""
    return "soc" in line and "(42)" in line and "mod38" not in line


class TestTaskList:
    """ "$ zest      # list tasks and shared parameters", e.g.
    "synth          ●  Synthesise `top`. Takes about two hours." and
    "top   = soc|alu|fpu|… (42)    Top-level module    default soc" """

    def _list(self, project, *, ran_first: bool = False) -> str:
        _write_session_project(project)
        if ran_first:
            # The doc's list shows synth, fmt and cmodel.build as cached and check_timing as not:
            # they can only be cached after a run, so run them first.
            first = project.zest("synth", "fmt", "cmodel.build")
            assert first.ok, first
            assert project.count("synth") == 1
        r = project.zest()
        assert r.ok, r
        return r.output

    @staticmethod
    def _cached_marker(output: str) -> str:
        """The marker from the legend, e.g. "●" in "● = cached"."""
        found = re.search(r"(\S+)\s*=\s*cached", output)
        assert found, output
        return found.group(1)

    def test_lists_the_tasks(self, project):
        output = self._list(project)
        for name in ["synth", "check_timing", "fmt", "cmodel.build"]:
            _task_line(output, name)

    def test_marks_the_cached_tasks_only(self, project):
        output = self._list(project, ran_first=True)
        marker = self._cached_marker(output)
        for name in ["synth", "fmt", "cmodel.build"]:
            assert marker in _task_line(output, name), output
        assert marker not in _task_line(output, "check_timing"), output

    def test_shows_the_first_docstring_line(self, project):
        output = self._list(project)
        assert "Synthesise `top`. Takes about two hours" in _task_line(output, "synth"), output
        assert "Fail if the synthesised design misses its timing target" in _task_line(output, "check_timing")
        assert "Format all RTL in place" in _task_line(output, "fmt")
        assert "Build the reference model" in _task_line(output, "cmodel.build")
        assert "Runs the synthesis tool" not in output

    def test_lists_the_shared_parameters(self, project):
        output = self._list(project)
        top = _param_line(output, "top")
        assert _many_choices(top), top
        assert "Top-level module" in top and "default" in top, top
        board = _param_line(output, "board")
        assert "small" in board and "large" in board, board
        assert "Target board" in board, board

    def test_runs_nothing(self, project):
        output = self._list(project)
        _task_line(output, "synth")  # the listing worked, and still nothing ran
        for name in ["synth", "check_timing", "fmt", "cmodel.build"]:
            assert project.count(name) == 0


class TestHelpExample:
    """ "$ zest check_timing --help", e.g.
    "top   = soc|alu|fpu|… (42)    Top-level module    default soc    (via synth, design_files)" and
    "needs: synth ← design_files, tool_version" """

    def _help(self, project) -> str:
        _write_session_project(project)
        r = project.zest("check_timing", "--help")
        assert r.ok, r
        return r.output

    def test_names_the_task_and_its_docstring(self, project):
        output = self._help(project)
        assert any(
            "check_timing" in line and "Fail if the synthesised design misses its timing target" in line
            for line in output.splitlines()
        ), output

    def test_shows_type_docstring_and_default(self, project):
        output = self._help(project)
        top = _param_line(output, "top")
        assert _many_choices(top), top
        assert "Top-level module" in top and "default" in top and "default soc" in re.sub(r"\s+", " ", top), top
        width = _param_line(output, "width")
        assert re.search(r"\bint\b", width) and "32" in width, width

    def test_shows_which_tasks_take_each_parameter(self, project):
        output = self._help(project)
        top = _param_line(output, "top")
        assert "synth" in top and "design_files" in top, top
        width = _param_line(output, "width")
        assert "synth" in width, width
        assert "design_files" not in width, width

    def test_shows_the_dependency_chain(self, project):
        output = self._help(project)
        needs = next((line for line in output.splitlines() if re.search(r"\bneeds\b", line)), None)
        assert needs, output
        for name in ["synth", "design_files", "tool_version"]:
            assert name in needs, needs
        assert needs.index("synth") < needs.index("design_files"), needs

    def test_runs_nothing(self, project):
        output = self._help(project)
        assert "Fail if the synthesised design misses its timing target" in output  # help was shown
        assert project.count("synth") == 0
        assert project.count("check_timing") == 0


class TestPlanExample:
    """ "$ zest check_timing --plan", e.g.
    "design_files, tool_version   evaluate",
    "synth                        run       rtl/alu.sv changed since the last run with these parameters" and
    "check_timing                 run       not cached" """

    def _plan_after_a_run(self, project, *, edit: bool) -> str:
        _write_session_project(project)
        assert project.zest("check_timing").ok
        assert project.count("synth") == 1
        project.clear_events()
        if edit:
            project.write("rtl/soc.sv", "module soc; wire w; endmodule\n")
        r = project.zest("check_timing", "--plan")
        assert r.ok, r
        return r.output

    def test_sources_are_evaluated(self, project):
        output = self._plan_after_a_run(project, edit=True)
        for name in ["design_files", "tool_version"]:
            assert re.search(r"evaluat", _plan_line(output, name), re.IGNORECASE), output

    def test_a_changed_file_is_the_reason_to_run(self, project):
        output = self._plan_after_a_run(project, edit=True)
        line = _plan_line(output, "synth")
        assert re.search(r"\brun\b", line), output
        assert "soc.sv" in line, output

    def test_a_changed_file_comes_with_how_long_the_last_run_took(self, project):
        """ "(last took 2h04m)\""""
        output = self._plan_after_a_run(project, edit=True)
        assert re.search(r"\(last took \d+(s|m\d\ds|h\d\dm)\)", _plan_line(output, "synth")), output

    def test_an_uncached_task_runs_because_it_is_not_cached(self, project):
        output = self._plan_after_a_run(project, edit=True)
        line = _plan_line(output, "check_timing")
        assert re.search(r"\brun\b", line), output
        assert "not cached" in line, output

    def test_an_unchanged_task_is_restored(self, project):
        output = self._plan_after_a_run(project, edit=False)
        assert re.search(r"restor", _plan_line(output, "synth"), re.IGNORECASE), output

    def test_runs_nothing(self, project):
        self._plan_after_a_run(project, edit=True)
        assert project.count("synth") == 0
        assert project.count("check_timing") == 0


def test_unknown_parameter_example(project):
    """ "$ zest check_timing widht=16" gives
    "error: nothing in this invocation takes `widht`. Did you mean `width`?" """
    _write_session_project(project)
    r = project.zest("check_timing", "widht=16")
    assert not r.ok, r
    assert re.search(r"\berror\b", r.output, re.IGNORECASE), r
    assert "widht" in r.output
    assert _suggests(r.output, "width"), r
    assert project.count("synth") == 0
    assert project.count("check_timing") == 0


class TestFailureMessage:
    """ "When a task fails, Zest prints the chain of tasks that led to it and a command that
    reruns just the failing task:" e.g. "check_timing → synth (top=alu width=16) failed" and
    "rerun with: zest synth top=alu width=16" """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, sh, Out
        from zest_testing import record

        def synth(top: str, width: int = 32, *, out: Out) -> Path:
            record("synth", top=top, width=width)
            if width == 16:
                sh("fake-tool exit 1")
            (out / "netlist.v").write_text("netlist")
            return out / "netlist.v"

        def check_timing(netlist=needs(synth)):
            record("check_timing")
    """

    def _fail(self, project) -> str:
        project.zestfile(self.ZESTFILE)
        r = project.zest("check_timing", "top=alu", "width=16")
        assert not r.ok, r
        assert project.count("synth") == 1
        assert project.count("check_timing") == 0
        return r.output

    @staticmethod
    def _rerun_line(output: str) -> str:
        line = next((line for line in output.splitlines() if re.search(r"^\s*rerun with:", line, re.IGNORECASE)), None)
        assert line, output
        return line

    def test_prints_the_chain(self, project):
        output = self._fail(project)
        line = next(
            (
                line
                for line in output.splitlines()
                if "check_timing" in line and re.search(r"\bsynth\b", line) and "failed" in line
            ),
            None,
        )
        assert line, output
        found = re.search(r"\bsynth\b", line)
        assert found, line
        synth_at = found.start()
        assert line.index("check_timing") < synth_at < line.index("failed"), line
        assert "top=alu" in line and "width=16" in line, line

    def test_prints_a_command_for_just_the_failing_task(self, project):
        line = self._rerun_line(self._fail(project))
        assert "zest synth" in line, line
        assert "top=alu" in line and "width=16" in line, line
        assert "check_timing" not in line, line

    def test_the_command_reruns_just_the_failing_task(self, project):
        line = self._rerun_line(self._fail(project))
        command = shlex.split(line[line.index("zest ") :].strip().strip("`"))
        assert command[0] == "zest", command
        project.clear_events()
        project.zest(*command[1:])
        assert [(e["top"], e["width"]) for e in project.events("synth")] == [("alu", 16)]
        assert project.count("check_timing") == 0
