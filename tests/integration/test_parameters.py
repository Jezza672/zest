"""Parameters on the command line.

Covers docs/Zestfiles.md "# Parameters" (the introduction and "## One set of values per
invocation"), "## Parameters that don't affect results", "## Aliases" and
"## Passing arguments through". Types, `@parameter` and presets have their own files.
"""

import re

import pytest


def _suggests(output: str, word: str) -> bool:
    """Whether `output` contains a "did you mean `word`" suggestion (with or without `key=`)."""
    return re.search(rf"did you mean\W+(?:[\w.]+=)?{re.escape(word)}\b", output, re.IGNORECASE) is not None


def _param_line(output: str, name: str) -> str:
    """The line of `--help` output that describes the parameter `name`."""
    for line in output.splitlines():
        if re.match(rf"\s*{re.escape(name)}\b", line):
            return line
    raise AssertionError(f"no line for parameter {name!r} in:\n{output}")


SAY_HELLO = """
    from zest_testing import record

    def say_hello(name: str, times: int = 1):
        record("say_hello", name=name, times=times, times_type=type(times).__name__)
        for _ in range(times):
            print("hello,", name)
"""

# The doc's check_timing example: check_timing needs synth, which needs design_files and
# tool_version. top is used by synth and design_files; width only by synth.
CHECK_TIMING = """
    from pathlib import Path
    from zest import needs, source, sh, Out
    from zest_testing import record

    @source
    def tool_version() -> str:
        return sh("fake-tool version", quiet=True).out

    @source
    def design_files(top: str) -> list[str]:
        record("design_files", top=top)
        return [f"{top}.sv"]

    @needs(tool_version)
    def synth(top: str, width: int = 32, srcs=needs(design_files), *, out: Out) -> Path:
        \"\"\"Synthesise `top`.\"\"\"
        record("synth", top=top, width=width)
        (out / "netlist.v").write_text(f"{top} {width}")
        return out / "netlist.v"

    def check_timing(netlist=needs(synth)):
        \"\"\"Fail if the synthesised design misses its timing target.\"\"\"
        record("check_timing")
"""


class TestKeyValue:
    """ "You can supply a task parameter from the command line as `key=value`" """

    def test_values_reach_the_task(self, project):
        """`$ zest say_hello name=John times=2`"""
        project.zestfile(SAY_HELLO)
        r = project.zest("say_hello", "name=John", "times=2")
        assert r.ok, r
        [event] = project.events("say_hello")
        assert event["name"] == "John"
        assert event["times"] == 2
        assert event["times_type"] == "int"
        assert "hello, John" in r.output

    def test_parameter_with_a_default_can_be_left_out(self, project):
        project.zestfile(SAY_HELLO)
        r = project.zest("say_hello", "name=John")
        assert r.ok, r
        assert project.events("say_hello")[0]["times"] == 1


class TestParametersThatCantBeSetOnTheCommandLine:
    """ "unless the parameter is a dependency (`needs`), an output (`Out` or `Scratch`) or
    pass-through arguments (`*args`)" """

    # ASSUMPTION: trying to set one of these is an error, rather than being silently ignored.

    def test_a_dependency(self, project):
        project.zestfile("""
            from pathlib import Path
            from zest import needs, Out
            from zest_testing import record

            def generate(*, out: Out) -> Path:
                record("generate")
                path = out / "name.txt"
                path.write_text("John")
                return path

            def greet(name_file=needs(generate)):
                record("greet", name_file=str(name_file))
        """)
        project.write("other.txt", "Jane")
        r = project.zest("greet", "name_file=other.txt")
        assert not r.ok, r
        assert "name_file" in r.output
        assert project.count("greet") == 0

    def test_an_out_directory(self, project):
        project.zestfile("""
            from zest import Out
            from zest_testing import record

            def build(*, out: Out):
                record("build", out=str(out))
        """)
        r = project.zest("build", "out=elsewhere")
        assert not r.ok, r
        assert "out" in r.output
        assert project.count("build") == 0

    def test_a_scratch_directory(self, project):
        project.zestfile("""
            from zest import Scratch
            from zest_testing import record

            def run(*, tmp: Scratch):
                record("run", tmp=str(tmp))
        """)
        r = project.zest("run", "tmp=elsewhere")
        assert not r.ok, r
        assert "tmp" in r.output
        assert project.count("run") == 0

    def test_pass_through_arguments(self, project):
        project.zestfile("""
            from zest import Out
            from zest_testing import record

            def sim(seed: int = 1, *args: str, out: Out):
                record("sim", seed=seed, args=list(args))
        """)
        r = project.zest("sim", "args=--verbose")
        assert not r.ok, r
        assert "args" in r.output
        assert project.count("sim") == 0


class TestOneSetOfValuesPerInvocation:
    """ "A `key=value` on the command line applies to every task in the invocation that has a
    parameter with that name, including dependencies. For example, `zest check_timing top=alu`
    passes `top` to both `synth` and `design_files`." """

    def test_value_reaches_the_dependencies(self, project):
        project.zestfile(CHECK_TIMING)
        r = project.zest("check_timing", "top=alu")
        assert r.ok, r
        assert [e["top"] for e in project.events("synth")] == ["alu"]
        assert [e["top"] for e in project.events("design_files")] == ["alu"]
        assert project.count("check_timing") == 1

    def test_value_reaches_every_task_named_on_the_command_line(self, project):
        project.zestfile("""
            from zest_testing import record

            def lint(top: str):
                record("lint", top=top)

            def docs(top: str = "soc"):
                record("docs", top=top)
        """)
        r = project.zest("lint", "docs", "top=alu")
        assert r.ok, r
        assert project.events("lint")[0]["top"] == "alu"
        assert project.events("docs")[0]["top"] == "alu"

    def test_value_reaches_tasks_in_included_zestfiles(self, project):
        project.zestfile("""
            from zest import include, needs
            from zest_testing import record

            cmodel = include("cmodel")

            def sim(top: str = "soc", model=needs(cmodel.build)):
                record("sim", top=top)
        """)
        project.zestfile(
            """
            from zest_testing import record

            def build(top: str = "cm"):
                record("cmodel.build", top=top)
        """,
            dir="cmodel",
        )
        r = project.zest("sim", "top=chip")
        assert r.ok, r
        assert project.events("sim")[0]["top"] == "chip"
        assert project.events("cmodel.build")[0]["top"] == "chip"


class TestCommandLineParametersIncludeDependencies:
    """ "A task's command-line parameters are therefore its own plus those of everything it
    depends on. `zest check_timing --help` lists them all, along with the task each one comes
    from." """

    def test_a_dependency_parameter_is_accepted(self, project):
        project.zestfile(CHECK_TIMING)
        r = project.zest("check_timing", "top=alu", "width=16")
        assert r.ok, r
        assert project.events("synth")[0]["width"] == 16

    def test_a_dependency_required_parameter_is_required(self, project):
        project.zestfile(CHECK_TIMING)
        r = project.zest("check_timing")
        assert not r.ok, r
        assert "top" in r.output
        assert project.count("synth") == 0
        assert project.count("check_timing") == 0

    def test_help_lists_them_with_the_task_each_comes_from(self, project):
        project.zestfile(CHECK_TIMING)
        r = project.zest("check_timing", "--help")
        assert r.ok, r
        top = _param_line(r.output, "top")
        assert "synth" in top and "design_files" in top, r
        width = _param_line(r.output, "width")
        assert "synth" in width, r
        assert "design_files" not in width, r


class TestPrefixes:
    """ "To give a value to just one task, or to just one included Zestfile, add a prefix:
    `synth.width=16`, `cmodel.top=model`." """

    TASKS = """
        from zest import needs
        from zest_testing import record

        def area(width: int = 1):
            record("area", width=width)

        def synth(width: int = 32):
            record("synth", width=width)

        def report(a=needs(area), s=needs(synth)):
            record("report")
    """

    def test_task_prefix_gives_the_value_to_that_task_only(self, project):
        project.zestfile(self.TASKS)
        r = project.zest("area", "synth", "synth.width=16")
        assert r.ok, r
        assert project.events("synth")[0]["width"] == 16
        assert project.events("area")[0]["width"] == 1

    def test_task_prefix_reaches_a_dependency(self, project):
        project.zestfile(self.TASKS)
        r = project.zest("report", "synth.width=16")
        assert r.ok, r
        assert project.events("synth")[0]["width"] == 16
        assert project.events("area")[0]["width"] == 1

    def test_task_prefix_beats_the_unprefixed_value(self, project):
        # ASSUMPTION: when both are given, the prefixed value wins for that task.
        project.zestfile(self.TASKS)
        r = project.zest("report", "width=8", "synth.width=16")
        assert r.ok, r
        assert project.events("synth")[0]["width"] == 16
        assert project.events("area")[0]["width"] == 8

    def _write_cmodel_project(self, project):
        project.zestfile("""
            from zest import include, needs
            from zest_testing import record

            cmodel = include("cmodel")

            def sim(top: str = "soc", model=needs(cmodel.build)):
                record("sim", top=top)
        """)
        project.zestfile(
            """
            from zest_testing import record

            def build(top: str = "cm"):
                record("cmodel.build", top=top)
        """,
            dir="cmodel",
        )

    def test_zestfile_prefix_gives_the_value_to_that_zestfile_only(self, project):
        self._write_cmodel_project(project)
        r = project.zest("sim", "cmodel.top=model")
        assert r.ok, r
        assert project.events("cmodel.build")[0]["top"] == "model"
        assert project.events("sim")[0]["top"] == "soc"

    def test_zestfile_prefix_alongside_an_unprefixed_value(self, project):
        self._write_cmodel_project(project)
        r = project.zest("sim", "top=chip", "cmodel.top=model")
        assert r.ok, r
        assert project.events("cmodel.build")[0]["top"] == "model"
        assert project.events("sim")[0]["top"] == "chip"


def test_tasks_dont_link_by_name(project):
    """ "Parameters link by name because they are command-line names. Tasks don't link by name" """
    project.zestfile("""
        from zest_testing import record

        def generate() -> str:
            record("generate")
            return "from generate"

        def greet(generate: str = "plain"):
            record("greet", generate=generate)
    """)
    r = project.zest("greet")
    assert r.ok, r
    assert project.events("greet")[0]["generate"] == "plain"
    assert project.count("generate") == 0


class TestErrors:
    """ "Zest reports an error, with a suggestion when there's a close match, for any of these:
    an unknown parameter name; a value that can't be converted to the parameter's type; a
    missing required parameter." """

    def test_unknown_name_with_a_close_match(self, project):
        project.zestfile(SAY_HELLO)
        r = project.zest("say_hello", "name=John", "tims=2")
        assert not r.ok, r
        assert "tims" in r.output
        assert _suggests(r.output, "times"), r
        assert project.count("say_hello") == 0

    def test_unknown_name_without_a_close_match(self, project):
        project.zestfile(SAY_HELLO)
        r = project.zest("say_hello", "name=John", "colour=red")
        assert not r.ok, r
        assert "colour" in r.output
        assert not re.search(r"did you mean", r.output, re.IGNORECASE), r
        assert project.count("say_hello") == 0

    def test_name_only_taken_by_a_task_outside_the_invocation(self, project):
        project.zestfile("""
            from zest_testing import record

            def lint(top: str = "soc"):
                record("lint", top=top)

            def synth(width: int = 32):
                record("synth", width=width)
        """)
        r = project.zest("lint", "width=16")
        assert not r.ok, r
        assert "width" in r.output
        assert project.count("lint") == 0
        assert project.count("synth") == 0

    def test_value_that_cant_be_converted(self, project):
        project.zestfile(SAY_HELLO)
        r = project.zest("say_hello", "name=John", "times=lots")
        assert not r.ok, r
        assert "times" in r.output
        assert "lots" in r.output
        assert project.count("say_hello") == 0

    def test_value_that_cant_be_converted_with_a_close_match(self, project):
        project.zestfile("""
            from typing import Literal
            from zest_testing import record

            def sim(mode: Literal["fast", "accurate"] = "fast"):
                record("sim", mode=mode)
        """)
        r = project.zest("sim", "mode=fsat")
        assert not r.ok, r
        assert "fsat" in r.output
        assert _suggests(r.output, "fast"), r
        assert project.count("sim") == 0

    def test_missing_required_parameter(self, project):
        project.zestfile(SAY_HELLO)
        r = project.zest("say_hello")
        assert not r.ok, r
        assert "name" in r.output
        assert project.count("say_hello") == 0

    def test_missing_required_parameter_with_a_close_match(self, project):
        project.zestfile(SAY_HELLO)
        r = project.zest("say_hello", "nmae=John")
        assert not r.ok, r
        assert _suggests(r.output, "name"), r
        assert project.count("say_hello") == 0


class TestUnkeyed:
    """ "Mark parameters such as thread counts or verbosity as `Unkeyed`, so that changing them
    doesn't rerun a cached task" """

    SYNTH = """
        from zest import Out, Unkeyed
        from zest_testing import record

        def synth(top: str, jobs: Unkeyed[int] = 8, *, out: Out):
            record("synth", top=top, jobs=jobs, jobs_type=type(jobs).__name__)
            (out / "netlist.v").write_text(f"netlist for {top}")
    """

    def test_the_task_receives_the_value(self, project):
        project.zestfile(self.SYNTH)
        r = project.zest("synth", "top=alu", "jobs=2")
        assert r.ok, r
        [event] = project.events("synth")
        assert event["jobs"] == 2
        assert event["jobs_type"] == "int"

    def test_changing_it_doesnt_rerun_a_cached_task(self, project):
        project.zestfile(self.SYNTH)
        assert project.zest("synth", "top=alu", "jobs=2").ok
        r = project.zest("synth", "top=alu", "jobs=4")
        assert r.ok, r
        assert project.count("synth") == 1
        assert (project.out_dir("synth", "top=alu", "jobs=4") / "netlist.v").read_text() == "netlist for alu"

    def test_changing_a_keyed_parameter_does_rerun(self, project):
        project.zestfile(self.SYNTH)
        assert project.zest("synth", "top=alu", "jobs=2").ok
        r = project.zest("synth", "top=uart", "jobs=2")
        assert r.ok, r
        assert [e["top"] for e in project.events("synth")] == ["alu", "uart"]


class TestAliases:
    """ "`bind` creates a new task with some of the parameters fixed. It is listed like any other
    task: `small_synth = synth.bind(width=8)`" """

    SYNTH = """
        from zest import Out
        from zest_testing import record

        def synth(top: str, width: int = 32, *, out: Out):
            \"\"\"Synthesise `top`.\"\"\"
            record("synth", top=top, width=width)
            (out / "netlist.v").write_text(f"{top} {width}")

        small_synth = synth.bind(width=8)
    """

    def test_runs_with_the_fixed_parameter(self, project):
        project.zestfile(self.SYNTH)
        r = project.zest("small_synth", "top=alu")
        assert r.ok, r
        assert [(e["top"], e["width"]) for e in project.events("synth")] == [("alu", 8)]

    def test_the_original_task_is_unchanged(self, project):
        project.zestfile(self.SYNTH)
        r = project.zest("synth", "top=alu")
        assert r.ok, r
        assert project.events("synth")[0]["width"] == 32

    def test_the_fixed_parameter_isnt_taken_from_the_command_line(self, project):
        # ASSUMPTION: a fixed parameter stays fixed. Zest may reject `width=16` or ignore it for
        # small_synth, but the bound task never runs with width=16.
        project.zestfile(self.SYNTH)
        r = project.zest("small_synth", "top=alu", "width=16")
        widths = [e["width"] for e in project.events("synth")]
        if r.ok:
            assert widths == [8], r
        else:
            assert widths == [], r
            assert "width" in r.output, r

    def test_listed_by_zest(self, project):
        project.zestfile(self.SYNTH)
        r = project.zest()
        assert r.ok, r
        assert re.search(r"^\s*small_synth\b", r.output, re.MULTILINE), r
        assert project.count("synth") == 0

    def test_listed_by_list(self, project):
        project.zestfile(self.SYNTH)
        r = project.zest("--list")
        assert r.ok, r
        assert re.search(r"\bsmall_synth\b", r.output), r


class TestPassThrough:
    """ "A task with `*args` receives everything after `--` on the command line, unchanged" """

    SIM = """
        from zest import sh, Out
        from zest_testing import record

        def sim(seed: int = 1, *args: str, out: Out):
            record("sim", seed=seed, args=list(args))
            sh(t"fake-tool argv --seed {seed} {args}", cwd=out)
    """

    def test_arguments_after_double_dash(self, project):
        """`$ zest sim seed=3 -- --verbose --trace`"""
        project.zestfile(self.SIM)
        r = project.zest("sim", "seed=3", "--", "--verbose", "--trace")
        assert r.ok, r
        [event] = project.events("sim")
        assert event["seed"] == 3
        assert event["args"] == ["--verbose", "--trace"]
        [tool] = project.events("fake-tool")
        assert tool["args"] == ["--seed", "3", "--verbose", "--trace"]

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(["seed=9"], id="key-value"),
            pytest.param(["--help"], id="zest-flag-help"),
            pytest.param(["--plan", "-j", "4"], id="zest-flags"),
            pytest.param(["two words", ""], id="spaces-and-empty"),
            pytest.param(["--", "x"], id="second-double-dash"),
        ],
    )
    def test_arguments_are_passed_unchanged(self, project, args):
        project.zestfile(self.SIM)
        r = project.zest("sim", "--", *args)
        assert r.ok, r
        [event] = project.events("sim")
        assert event["args"] == args
        assert event["seed"] == 1
        assert project.events("fake-tool")[0]["args"] == ["--seed", "1", *args]

    def test_no_arguments_without_double_dash(self, project):
        project.zestfile(self.SIM)
        r = project.zest("sim")
        assert r.ok, r
        assert project.events("sim")[0]["args"] == []


class TestPrefixedErrors:
    """ "Zest reports an error, with a suggestion when there's a close match, for any of these:
    an unknown parameter name; a value that can't be converted to the parameter's type" (the
    same errors apply to prefixed values like `synth.width=16`)."""

    TASKS = """
        from zest_testing import record

        def synth(width: int = 32):
            record("synth", width=width)
    """

    def test_unknown_name_after_a_task_prefix(self, project):
        project.zestfile(self.TASKS)
        r = project.zest("synth", "synth.widht=16")
        assert not r.ok, r
        assert "widht" in r.output
        assert _suggests(r.output, "width"), r
        assert project.count("synth") == 0

    def test_value_that_cant_be_converted_after_a_task_prefix(self, project):
        project.zestfile(self.TASKS)
        r = project.zest("synth", "synth.width=wide")
        assert not r.ok, r
        assert "wide" in r.output
        assert project.count("synth") == 0

    def test_prefix_that_names_nothing_in_the_invocation(self, project):
        # ASSUMPTION: a prefix that matches no task or included Zestfile in the invocation is
        # an error, like an unknown parameter name.
        project.zestfile(self.TASKS)
        r = project.zest("synth", "nothing.width=16")
        assert not r.ok, r
        assert "nothing" in r.output
        assert project.count("synth") == 0
