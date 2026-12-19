"""The command line: the synopsis, every row of the flag table, and tab completion.

Covers docs/Zestfiles.md "# Command line" up to the example console session, which is in
test_cli_session.py. Flags that other sections cover in depth (`--where`, `--log`, `--why`, ...)
are checked here only as the flag table describes them.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import ClassVar

import pytest


def _line_for(output: str, name: str) -> str:
    """The first line of `output` that mentions `name` as a whole word."""
    for line in output.splitlines():
        if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", line):
            return line
    raise AssertionError(f"no line mentioning {name!r} in:\n{output}")


def _param_line(output: str, name: str) -> str:
    """The line of `--help` output that describes the parameter `name`."""
    for line in output.splitlines():
        if re.match(rf"\s*{re.escape(name)}\b", line):
            return line
    raise AssertionError(f"no line for parameter {name!r} in:\n{output}")


def _complete(project, *words: str, cwd=None) -> set[str]:
    """Tab-completion candidates for `zest WORDS...`, where the last word is the one being completed.

    ASSUMPTION: the doc doesn't say how the completion script gets candidates from Zest. We
    assume the script runs `zest __complete WORD...` with the words typed after `zest` (the last
    one possibly empty), and Zest prints one candidate per line, optionally followed by a tab and
    a description. `__complete` can't clash with a task, because names starting with `_` aren't
    tasks. A candidate for a `key=value` word may be printed with or without `key=`, so both
    forms are returned.
    """
    r = project.zest("__complete", *words, cwd=cwd)
    assert r.ok, r
    found = set()
    for line in r.out.splitlines():
        word = line.split("\t", 1)[0].strip()
        if word:
            found.add(word)
            if "=" in word:
                found.add(word.split("=", 1)[1])
    return found


def _mentions_path(output: str, path: Path, root: Path) -> bool:
    """Whether `output` shows `path`, either absolute or relative to `root`."""
    forms = set()
    for p in {path, path.resolve()}:
        forms.add(str(p))
        for r in {root, root.resolve()}:
            try:
                forms.add(str(p.relative_to(r)))
            except ValueError:
                pass
    return any(form in output for form in forms)


def _plan_line(output: str, name: str) -> str:
    """The line of `--plan` output for task `name`: it names the task and an action."""
    for line in output.splitlines():
        if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", line) and re.search(
            r"\b(restor\w*|run\w*|evaluat\w*)", line, re.IGNORECASE
        ):
            return line
    raise AssertionError(f"no plan line for {name!r} in:\n{output}")


def test_synopsis(project):
    """ "$ zest <task>... [key=value]... [flags] [-- args]" """
    project.zestfile("""
        from zest import Out
        from zest_testing import record

        def sim(seed: int = 1, *args: str, out: Out):
            record("sim", seed=seed, args=list(args))

        def lint(strict: bool = False):
            record("lint", strict=strict)
    """)
    # ASSUMPTION: with several tasks, the arguments after `--` go to the tasks that take `*args`,
    # and the others don't mind.
    r = project.zest("sim", "lint", "seed=3", "strict=yes", "-j", "2", "--", "--verbose")
    assert r.ok, r
    [sim] = project.events("sim")
    assert (sim["seed"], sim["args"]) == (3, ["--verbose"])
    assert project.events("lint")[0]["strict"] is True


# --help, -h -------------------------------------------------------------------------------------

HELP_PROJECT = """
    from pathlib import Path
    from typing import Literal
    from zest import needs, source, sh, Out
    from zest_testing import record

    @source
    def tool_version() -> str:
        return sh("fake-tool version", quiet=True).out

    @source
    def design_files(top: str) -> list[str]:
        return [f"{top}.sv"]

    @needs(tool_version)
    def synth(top: str = "soc", width: int = 32, effort: Literal["low", "high"] = "low",
              srcs=needs(design_files), *, out: Out) -> Path:
        \"\"\"Synthesise `top`.\"\"\"
        record("synth", top=top, width=width)
        (out / "netlist.v").write_text("netlist")
        return out / "netlist.v"

    def check_timing(netlist=needs(synth)):
        \"\"\"Fail if the synthesised design misses its timing target.\"\"\"
        record("check_timing")

    def lint(strict: bool = False):
        \"\"\"Lint the RTL.\"\"\"
        record("lint")
"""


class TestHelpFlag:
    """ "| `--help`, `-h` | With task names, shows everything about those tasks: each parameter
    (including those of dependencies) with its type, choices, default and where its value comes
    from, plus the dependency chain and where outputs go. |" """

    def _help(self, project, *args: str) -> str:
        project.zestfile(HELP_PROJECT)
        r = project.zest(*args, "--help")
        assert r.ok, r
        return r.output

    def test_parameter_type_and_default(self, project):
        line = _param_line(self._help(project, "synth"), "width")
        assert "int" in line and "32" in line, line

    def test_parameters_of_dependencies(self, project):
        output = self._help(project, "check_timing")
        for name in ["top", "width", "effort"]:
            _param_line(output, name)

    def test_choices(self, project):
        line = _param_line(self._help(project, "check_timing"), "effort")
        assert "low" in line and "high" in line, line

    def test_where_the_value_comes_from(self, project):
        # ASSUMPTION: a value given on the command line is shown, and marked as coming from it.
        project.zestfile(HELP_PROJECT)
        r = project.zest("check_timing", "width=16", "--help")
        assert r.ok, r
        line = _param_line(r.output, "width")
        assert "16" in line, line
        assert re.search(r"command[- ]line|\bcli\b", line, re.IGNORECASE), line

    def test_dependency_chain(self, project):
        line = _line_for(self._help(project, "check_timing"), "needs")
        for name in ["synth", "design_files", "tool_version"]:
            assert name in line, line

    def test_where_outputs_go(self, project):
        project.zestfile(HELP_PROJECT)
        r = project.zest("synth", "--help")
        assert r.ok, r
        where = project.out_dir("synth")
        assert where.is_absolute(), where  # `--where` prints a real directory path
        assert "synth" in str(where), where
        assert _mentions_path(r.output, where, project.root), r

    def test_short_form(self, project):
        project.zestfile(HELP_PROJECT)
        long = project.zest("check_timing", "--help")
        short = project.zest("check_timing", "-h")
        assert long.ok and short.ok, (long, short)
        assert "Fail if the synthesised design misses its timing target" in short.output, short
        assert short.output == long.output

    def test_several_tasks(self, project):
        output = self._help(project, "synth", "lint")
        assert "Synthesise `top`." in output
        assert "Lint the RTL." in output

    def test_runs_nothing(self, project):
        output = self._help(project, "check_timing")
        assert "Fail if the synthesised design misses its timing target" in output
        assert project.count("synth") == 0
        assert project.count("check_timing") == 0


# --list [--all] -----------------------------------------------------------------------------------


class TestListFlag:
    """ "| `--list [--all]` | Lists tasks. `--all` includes hidden tasks. |" """

    ZESTFILE = """
        from zest import hidden, source
        from zest_testing import record

        @source
        def inputs() -> list[str]:
            return ["a.sv"]

        def build():
            \"\"\"Build everything.\"\"\"
            record("build")

        @hidden
        def secret():
            record("secret")
    """

    def test_lists_tasks(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("--list")
        assert r.ok, r
        assert re.search(r"\bbuild\b", r.output), r
        assert not re.search(r"\bsecret\b", r.output), r
        assert not re.search(r"\binputs\b", r.output), r
        assert project.count("build") == 0

    def test_all_includes_hidden_tasks(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("--list", "--all")
        assert r.ok, r
        for name in ["build", "secret", "inputs"]:
            assert re.search(rf"\b{name}\b", r.output), r


# --plan -------------------------------------------------------------------------------------------

PLAN_PROJECT = """
    from pathlib import Path
    from zest import needs, source, Out
    from zest_testing import record

    @source
    def settings() -> str:
        return "fixed"

    def build(src: Path = Path("in.txt"), s=needs(settings), *, out: Out) -> Path:
        record("build")
        (out / "built.txt").write_text(src.read_text())
        return out / "built.txt"

    def report(b=needs(build)):
        record("report")
"""


class TestPlanFlag:
    """ "| `--plan` | Shows what would happen, without running anything: for each task, whether it
    would be restored, run or evaluated, and why. |" """

    def _setup(self, project):
        project.zestfile(PLAN_PROJECT)
        project.write("in.txt", "one")

    def test_runs_nothing(self, project):
        self._setup(project)
        r = project.zest("report", "--plan")
        assert r.ok, r
        _plan_line(r.output, "build")
        assert project.count("build") == 0
        assert project.count("report") == 0

    def test_run(self, project):
        self._setup(project)
        r = project.zest("report", "--plan")
        assert r.ok, r
        assert re.search(r"\brun\b", _plan_line(r.output, "build")), r
        assert re.search(r"\brun\b", _plan_line(r.output, "report")), r

    def test_restored(self, project):
        self._setup(project)
        assert project.zest("report").ok
        r = project.zest("report", "--plan")
        assert r.ok, r
        assert re.search(r"restor", _plan_line(r.output, "build"), re.IGNORECASE), r
        assert project.count("build") == 1

    def test_evaluated(self, project):
        self._setup(project)
        r = project.zest("report", "--plan")
        assert r.ok, r
        assert re.search(r"evaluat", _plan_line(r.output, "settings"), re.IGNORECASE), r

    def test_why(self, project):
        self._setup(project)
        assert project.zest("report").ok
        project.write("in.txt", "two")
        r = project.zest("report", "--plan")
        assert r.ok, r
        line = _plan_line(r.output, "build")
        assert re.search(r"\brun\b", line), r
        assert "in.txt" in line, r
        assert "not cached" in _plan_line(r.output, "report"), r


# --why --------------------------------------------------------------------------------------------

WHY_PROJECT = """
    from pathlib import Path
    from zest import needs, Out
    from zest_testing import record

    def gen(spec: Path = Path("spec.txt"), *, out: Out) -> Path:
        record("gen")
        (out / "gen.txt").write_text(spec.read_text())
        return out / "gen.txt"

    def build(width: int = 8, src: Path = Path("in.txt"), g=needs(gen), *, out: Out):
        record("build")
        (out / "build.txt").write_text(f"{width} {src.read_text()} {g.read_text()}")
"""


class TestWhyFlag:
    """ "| `--why` | Explains why a task would rerun, naming the file, parameter, dependency or code
    that changed. |" """

    def _setup(self, project):
        project.zestfile(WHY_PROJECT)
        project.write("spec.txt", "spec")
        project.write("in.txt", "in")
        assert project.zest("build").ok
        assert project.count("build") == 1
        project.clear_events()

    def test_names_the_file(self, project):
        self._setup(project)
        project.write("in.txt", "changed")
        r = project.zest("build", "--why")
        assert r.ok, r
        assert "in.txt" in r.output, r

    def test_names_the_parameter(self, project):
        self._setup(project)
        r = project.zest("build", "width=16", "--why")
        assert r.ok, r
        assert re.search(r"\bwidth\b", r.output), r

    def test_names_the_dependency(self, project):
        self._setup(project)
        project.write("spec.txt", "changed")
        r = project.zest("build", "--why")
        assert r.ok, r
        assert re.search(r"\bgen\b", r.output), r

    def test_names_the_code(self, project):
        # ASSUMPTION: a code change is reported with the word "code".
        self._setup(project)
        project.zestfile(WHY_PROJECT.replace('record("build")', 'record("build", edited=True)'))
        r = project.zest("build", "--why")
        assert r.ok, r
        assert re.search(r"\bcode\b", r.output, re.IGNORECASE), r

    def test_runs_nothing(self, project):
        self._setup(project)
        project.write("in.txt", "changed")
        r = project.zest("build", "--why")
        assert r.ok, r
        assert project.count("build") == 0
        assert project.count("gen") == 0


# --log --------------------------------------------------------------------------------------------


class TestLogFlag:
    """ "| `--log` | Shows the log of a task's most recent run, cached or not. |" """

    def test_cached_task(self, project):
        project.zestfile("""
            from zest import Out
            from zest_testing import record

            def build(*, out: Out):
                record("build")
                print("build-marker-4711")
                (out / "x.txt").write_text("x")
        """)
        assert project.zest("build").ok
        assert project.zest("build").ok  # restored, so it doesn't print again
        r = project.zest("build", "--log")
        assert r.ok, r
        assert "build-marker-4711" in r.output, r
        assert project.count("build") == 1

    def test_uncached_task_shows_its_most_recent_run(self, project):
        project.zestfile("""
            from zest import Unkeyed
            from zest_testing import record

            def ping(label: Unkeyed[str] = "none"):
                record("ping")
                print(f"ping-{label}")
        """)
        assert project.zest("ping", "label=first").ok
        assert project.zest("ping", "label=second").ok
        r = project.zest("ping", "--log")
        assert r.ok, r
        assert "ping-second" in r.output, r
        assert "ping-first" not in r.output, r
        assert project.count("ping") == 2


# --where ------------------------------------------------------------------------------------------


class TestWhereFlag:
    """ "| `--where` | Prints a task's output directory. |" """

    ZESTFILE = """
        from zest import Out
        from zest_testing import record

        def synth(width: int = 32, *, out: Out):
            record("synth", width=width)
            (out / "netlist.v").write_text(f"width {width}")
    """

    def test_prints_the_directory_the_task_writes_to(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth", "width=16").ok
        where = project.out_dir("synth", "width=16")
        assert (where / "netlist.v").read_text() == "width 16"

    def test_printed_without_running_the_task(self, project):
        project.zestfile(self.ZESTFILE)
        where = project.out_dir("synth")
        assert project.count("synth") == 0
        assert project.zest("synth").ok
        assert (where / "netlist.v").read_text() == "width 32"

    def test_depends_on_the_parameters(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.out_dir("synth", "width=16") != project.out_dir("synth", "width=8")


# --what <path> ------------------------------------------------------------------------------------


class TestWhatFlag:
    """ "| `--what <path>` | Shows the task and parameter values that produced a file or directory, and
    the command that rebuilds it. |" """

    ZESTFILE = """
        from zest import creates, sh, Out
        from zest_testing import record

        def synth(top: str = "soc", width: int = 32, *, out: Out):
            record("synth", top=top, width=width)
            (out / "netlist.v").write_text(f"{top} {width}")

        @creates("gen/regs.txt")
        def regs(block: str = "uart"):
            record("regs", block=block)
            sh(t"fake-tool write gen/regs.txt {block}")
    """

    def _built(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth", "top=alu", "width=16").ok
        project.clear_events()
        return project.out_dir("synth", "top=alu", "width=16")

    def test_a_file_in_an_output_directory(self, project):
        """ "given a file or directory, it shows the task and parameter values that produced it\""""
        where = self._built(project)
        r = project.zest("--what", str(where / "netlist.v"))
        assert r.ok, r
        assert re.search(r"\bsynth\b", r.output), r
        assert "top=alu" in r.output and "width=16" in r.output, r
        assert project.count("synth") == 0

    def test_a_directory(self, project):
        """ "given a file or directory\""""
        where = self._built(project)
        r = project.zest("--what", str(where))
        assert r.ok, r
        assert re.search(r"\bsynth\b", r.output), r
        assert "top=alu" in r.output and "width=16" in r.output, r

    def test_shows_the_command_that_rebuilds_it(self, project):
        """ "and the command that rebuilds it.\""""
        where = self._built(project)
        r = project.zest("--what", str(where / "netlist.v"))
        assert r.ok, r
        line = next((l for l in r.output.splitlines() if re.search(r"zest\s+synth\b", l)), None)
        assert line, r
        assert "top=alu" in line and "width=16" in line, line
        # The command does rebuild it: running what it says makes the file again.
        command = line[line.index("zest ") :].strip().strip("`").split()
        shutil.rmtree(where)
        again = project.zest(*command[1:])
        assert again.ok, again
        assert (where / "netlist.v").read_text() == "alu 16"

    def test_a_path_is_relative_to_where_zest_was_run(self, project):
        """Paths given on the command line are relative to the directory you ran `zest` from (see "# Working directories")."""
        where = self._built(project)
        rel = os.path.relpath(where / "netlist.v", project.path("elsewhere"))
        project.path("elsewhere").mkdir()
        r = project.zest("--what", rel, cwd="elsewhere")
        assert r.ok, r
        assert "width=16" in r.output, r

    def test_a_fixed_place_output(self, project):
        """ "given a file or directory, it shows the task and parameter values that produced it\""""
        project.zestfile(self.ZESTFILE)
        assert project.zest("regs", "block=pcie").ok
        r = project.zest("--what", "gen/regs.txt")
        assert r.ok, r
        assert re.search(r"\bregs\b", r.output) and "block=pcie" in r.output, r

    def test_a_file_zest_didnt_produce_is_an_error(self, project):
        """`--what` answers for "a file or directory" that a task produced; for any other file there's no answer."""
        # ASSUMPTION: asking about a file no task produced fails, rather than printing nothing and succeeding.
        project.zestfile(self.ZESTFILE)
        project.write("notes.txt", "mine")
        r = project.zest("--what", "notes.txt")
        assert not r.ok, r


# --rerun[=task,...] -------------------------------------------------------------------------------


class TestRerunFlag:
    """ "| `--rerun[=task,...]` | Ignores the cache for all tasks, or just for the listed ones.
    Results are still stored. |" """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, Out, Unkeyed
        from zest_testing import record

        def dep(*, out: Out) -> Path:
            record("dep")
            (out / "dep.txt").write_text("dep")
            return out / "dep.txt"

        def top(d=needs(dep), *, out: Out):
            record("top")
            (out / "top.txt").write_text("top")

        def other(*, out: Out):
            record("other")
            (out / "other.txt").write_text("other")

        def stamp(label: Unkeyed[str] = "one", *, out: Out):
            record("stamp", label=label)
            (out / "label.txt").write_text(label)
    """

    def test_all_tasks(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("top").ok
        r = project.zest("top", "--rerun")
        assert r.ok, r
        assert project.count("dep") == 2
        assert project.count("top") == 2

    def test_just_the_listed_task(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("top").ok
        r = project.zest("top", "--rerun=top")
        assert r.ok, r
        assert project.count("top") == 2
        assert project.count("dep") == 1

    def test_several_listed_tasks(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("top", "other").ok
        r = project.zest("top", "other", "--rerun=dep,other")
        assert r.ok, r
        assert project.count("dep") == 2
        assert project.count("other") == 2
        assert project.count("top") == 1

    def test_results_are_still_stored(self, project):
        # The Unkeyed label changes the output without changing the cache key, so the stored
        # result shows whether the rerun's result replaced the first one.
        project.zestfile(self.ZESTFILE)
        assert project.zest("stamp", "label=one").ok
        r = project.zest("stamp", "label=two", "--rerun")
        assert r.ok, r
        assert project.count("stamp") == 2
        where = project.out_dir("stamp")
        shutil.rmtree(where)
        r = project.zest("stamp")
        assert r.ok, r
        assert project.count("stamp") == 2
        assert (where / "label.txt").read_text() == "two"


# --keep-going, -k ---------------------------------------------------------------------------------


class TestKeepGoingFlag:
    """ "| `--keep-going`, `-k` | Keeps running independent tasks after one fails. |" """

    # `after` can only start once `bad` has failed: it needs `waiter`, which waits for the flag
    # file that `bad` writes just before it fails. `waiter` and `bad` are independent.
    ZESTFILE = """
        import os
        import time
        from pathlib import Path
        from zest import needs, TaskFailed
        from zest_testing import record, wait_for_file

        FLAG = Path(os.environ["ZEST_TEST_BARRIERS"]) / "bad-failed"

        def bad():
            record("bad")
            FLAG.parent.mkdir(parents=True, exist_ok=True)
            FLAG.touch()
            raise TaskFailed("bad failed")

        def waiter():
            wait_for_file(FLAG)
            time.sleep(0.3)

        def after(w=needs(waiter)):
            record("after")
    """

    @pytest.mark.parametrize("flag", ["--keep-going", "-k"])
    def test_independent_tasks_keep_running(self, project, flag):
        project.zestfile(self.ZESTFILE)
        r = project.zest("bad", "after", flag, "-j", "4")
        assert not r.ok, r
        assert project.count("bad") == 1
        assert project.count("after") == 1

    def test_without_it_nothing_new_starts_after_a_failure(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("bad", "after", "-j", "4")
        assert not r.ok, r
        assert project.count("bad") == 1
        assert project.count("after") == 0


# -j <n> -------------------------------------------------------------------------------------------


def _max_overlap(events: list[dict]) -> int:
    """The largest number of tasks running at once, from their "start" and "end" events."""
    points = sorted((e["time"], 1 if e["name"] == "start" else -1) for e in events)
    running = most = 0
    for _, step in points:
        running += step
        most = max(most, running)
    return most


class TestJobsFlag:
    """ "| `-j <n>` | Lets local tasks use `n` CPUs in total. This is the `cpus` setting. |" """

    def test_one_cpu_runs_one_task_at_a_time(self, project):
        project.zestfile("""
            import time
            from zest_testing import record

            def _work(name):
                record("start", task=name)
                time.sleep(0.2)
                record("end", task=name)

            def a():
                _work("a")

            def b():
                _work("b")

            def c():
                _work("c")
        """)
        r = project.zest("a", "b", "c", "-j", "1")
        assert r.ok, r
        events = project.events("start") + project.events("end")
        assert len(events) == 6
        assert _max_overlap(events) == 1

    def test_two_cpus_run_two_tasks_at_a_time(self, project):
        # The barrier only opens when two tasks are running together.
        project.zestfile("""
            import time
            from zest_testing import barrier, record

            def _work(name):
                record("start", task=name)
                barrier("pair", 2, timeout=10)
                time.sleep(0.2)
                record("end", task=name)

            def a():
                _work("a")

            def b():
                _work("b")

            def c():
                _work("c")
        """)
        r = project.zest("a", "b", "c", "-j", "2")
        assert r.ok, r
        events = project.events("start") + project.events("end")
        assert len(events) == 6
        assert _max_overlap(events) == 2


# --on <executors> ---------------------------------------------------------------------------------


class TestOnFlag:
    """ "| `--on <executors>` | Runs tasks with the given executors, e.g. `--on=farm`, `--on=local,farm`
    or `--on=all`. This is the `executor` setting. |" """

    ZESTFILE = """
        from zest import executor, runs_on
        from zest_testing import record

        executor("farm", submit="fake-farm --cpus {cpus} -- {command}", max_jobs=10)

        def job():
            record("job")

        @runs_on("farm")
        def farm_job():
            record("farm_job")
    """

    @pytest.mark.parametrize("args", [["--on=farm"], ["--on", "farm"]], ids=["equals", "space"])
    def test_runs_on_the_given_executor(self, project, args):
        project.zestfile(self.ZESTFILE)
        r = project.zest("job", *args)
        assert r.ok, r
        assert project.count("job") == 1
        assert project.count("fake-farm.submit") == 1

    def test_local_overrides_the_task_default(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("farm_job", "--on=local")
        assert r.ok, r
        assert project.count("farm_job") == 1
        assert project.count("fake-farm.submit") == 0

    @pytest.mark.parametrize("value", ["local,farm", "all"])
    def test_lists_and_all_are_accepted(self, project, value):
        """`--on=local,farm` and `--on=all` (executors in depth: test_executors.py)."""
        project.zestfile(self.ZESTFILE)
        r = project.zest("job", "farm_job", f"--on={value}")
        assert r.ok, r
        assert project.count("job") == 1 and project.count("farm_job") == 1
        assert project.count("fake-farm.submit") == 0 or project.count("fake-farm.done") == project.count(
            "fake-farm.submit"
        )

    def test_is_the_executor_setting(self, project):
        """ "This is the `executor` setting.\""""
        project.zestfile(self.ZESTFILE)
        r = project.zest("job", env={"ZEST_EXECUTOR": "farm"})
        assert r.ok, r
        assert project.count("fake-farm.submit") == 1


# --preset <name> ----------------------------------------------------------------------------------


def test_preset_flag(project):
    """ "| `--preset <name>` | Applies a preset. |" """
    project.zestfile("""
        from zest import presets
        from zest_testing import record

        presets(small=dict(width=8), large=dict(width=64))

        def synth(width: int = 32):
            record("synth", width=width)
    """)
    r = project.zest("synth", "--preset", "large")
    assert r.ok, r
    assert project.events("synth")[0]["width"] == 64


# --force ------------------------------------------------------------------------------------------


class TestForceFlag:
    """ "| `--force` | Goes ahead where Zest would otherwise stop: restoring from the cache may replace or remove
    files that Zest has no copy of, and tasks that don't fit any executor in use run anyway, on their own. |" """

    # gen/out.txt is a fixed-place output. Running with spec "A", then "B", then "A" again makes
    # the third run a cache hit that has to restore gen/out.txt over a file the user has edited.
    ZESTFILE = """
        from pathlib import Path
        from zest import creates
        from zest_testing import record

        @creates("gen/out.txt")
        def gen(spec: Path = Path("spec.txt")):
            record("gen", spec=spec.read_text())
            target = spec.parent / "gen" / "out.txt"
            target.parent.mkdir(exist_ok=True)
            target.write_text(spec.read_text())
    """

    def _edited_output_needing_restore(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("spec.txt", "A")
        assert project.zest("gen").ok
        project.write("spec.txt", "B")
        assert project.zest("gen").ok
        assert [e["spec"] for e in project.events("gen")] == ["A", "B"]
        project.write("spec.txt", "A")
        project.write("gen/out.txt", "my edits")

    def test_without_it_edited_files_are_kept(self, project):
        self._edited_output_needing_restore(project)
        r = project.zest("gen")
        assert not r.ok, r
        assert project.read("gen/out.txt") == "my edits"
        assert project.count("gen") == 2  # it was a restore that was refused, not a rerun

    def test_the_error_names_the_file_and_says_what_to_do(self, project):
        """ "Zest doesn't ask questions while it runs. When something needs your decision, it stops with an
        error that says what to do.\" - and Outputs: "an error that names the file and tells you to delete it or pass `--force`"."""
        self._edited_output_needing_restore(project)
        r = project.zest_tty("gen", timeout=60)  # a terminal, with nobody to answer
        assert not r.ok, r
        assert "gen/out.txt" in r.out, r
        assert "--force" in r.out, r
        assert project.read("gen/out.txt") == "my edits"

    def test_with_it_the_restore_removes_files_zest_has_no_copy_of(self, project):
        """ "replace or remove files that Zest has no copy of\""""
        # ASSUMPTION: a file you added to an output directory that a restore has to replace counts as
        # a file Zest has no copy of, so the restore stops without `--force` and removes it with it.
        project.zestfile("""
            from zest import Out
            from zest_testing import record

            def sim(seed: int = 1, config: str = "a", *, out: Out = ".build/seed_{seed}/"):
                record("sim", config=config)
                (out / "result.txt").write_text(config)
        """)
        assert project.zest("sim", "config=a").ok
        assert project.zest("sim", "config=b").ok
        stray = project.path(".build/seed_1/notes.txt")
        stray.write_text("mine")
        refused = project.zest("sim", "config=a")
        assert not refused.ok, refused
        assert stray.exists()
        forced = project.zest("sim", "config=a", "--force")
        assert forced.ok, forced
        assert [e["config"] for e in project.events("sim")] == ["a", "b"]
        assert project.read(".build/seed_1/result.txt") == "a"
        assert not stray.exists()

    def test_with_it_the_restore_overwrites_them(self, project):
        self._edited_output_needing_restore(project)
        r = project.zest("gen", "--force")
        assert r.ok, r
        assert project.read("gen/out.txt") == "A"
        assert project.count("gen") == 2  # restored, not run again


# --cache ------------------------------------------------------------------------------------------


class TestCacheFlag:
    """ "| `--cache [--clear]` | Shows cache usage. `--clear` empties the cache. |" """

    ZESTFILE = """
        from zest import Out
        from zest_testing import record

        def synth(*, out: Out):
            record("synth")
            (out / "netlist.v").write_text("x" * 10000)
    """

    def test_shows_usage(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth").ok
        r = project.zest("--cache")
        assert r.ok, r
        assert re.search(r"\bsynth\b", r.output), r
        assert project.count("synth") == 1

    def test_without_clear_it_keeps_the_cache(self, project):
        """ "`--cache` Shows cache usage.\" - it doesn't empty it."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth").ok
        assert project.zest("--cache").ok
        assert project.zest("synth").ok
        assert project.count("synth") == 1

    def test_clears_it(self, project):
        """ "`--clear` empties the cache.\""""
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth").ok
        r = project.zest("--cache", "--clear")
        assert r.ok, r
        assert project.zest("synth").ok
        assert project.count("synth") == 2

    def test_clears_it_without_asking(self, project):
        """ "`--clear` empties the cache without asking\" (and "Zest doesn't ask questions while it runs")."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth").ok
        r = project.zest_tty("--cache", "--clear", timeout=60)  # a terminal with nobody typing
        assert r.ok, r
        assert project.zest("synth").ok
        assert project.count("synth") == 2


# -C <dir> -----------------------------------------------------------------------------------------


class TestDirectoryFlag:
    """ "| `-C <dir>` | Runs as if `zest` were started in `<dir>`. |" """

    def test_uses_the_zestfile_found_from_dir(self, project):
        project.zestfile(
            """
            from zest_testing import record

            def job():
                record("job")
        """,
            dir="sub",
        )
        r = project.zest("-C", "sub", "job")
        assert r.ok, r
        assert project.count("job") == 1

    def test_paths_are_relative_to_dir(self, project):
        project.zestfile("""
            from pathlib import Path
            from zest_testing import record

            def show(file: Path):
                record("show", content=file.read_text())
        """)
        project.write("data.txt", "top-level data")
        project.write("sub/data.txt", "data in sub")
        r = project.zest("-C", "sub", "show", "file=data.txt")
        assert r.ok, r
        assert project.events("show")[0]["content"] == "data in sub"

    def test_from_outside_the_project(self, project):
        project.zestfile("""
            from zest_testing import record

            def job():
                record("job")
        """)
        outside = project.root.parent / "elsewhere"
        outside.mkdir()
        r = project.zest("-C", os.path.relpath(project.root, outside), "job", cwd=outside)
        assert r.ok, r
        assert project.count("job") == 1


# --completions <shell> ----------------------------------------------------------------------------


class TestCompletionsFlag:
    """ "| `--completions <shell>` | Prints a tab-completion script for bash, zsh or fish. |" """

    # ASSUMPTION: the script is meant to be loaded into the shell (e.g. `source <(zest
    # --completions bash)` or `eval "$(zest --completions zsh)"`), and registers completion for
    # the `zest` command when it is.
    REGISTERED: ClassVar[dict[str, list[str]]] = {
        "bash": ["bash", "--norc", "--noprofile", "-c", 'source "$1" >/dev/null && complete -p zest', "_"],
        "zsh": [
            "zsh",
            "-f",
            "-c",
            'autoload -Uz compinit && compinit -u -D && source "$1" >/dev/null; (( $+_comps[zest] ))',
            "_",
        ],
        "fish": ["fish", "--no-config", "-c", "source $argv[1]; complete -c zest | string length -q"],
    }

    @pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
    def test_prints_a_script_that_registers_completion(self, project, tmp_path, shell):
        project.zestfile("""
            def build():
                pass
        """)
        r = project.zest("--completions", shell)
        assert r.ok, r
        assert r.out.strip(), r
        assert "zest" in r.out and re.search(r"\bcomplete\b|compdef", r.out), r
        if shutil.which(shell) is None:
            return  # the script is checked above; loading it needs the shell itself
        script = tmp_path / f"zest-completion.{shell}"
        script.write_text(r.out)
        check = subprocess.run(
            [*self.REGISTERED[shell], str(script)],
            capture_output=True,
            text=True,
            env=project.env,
            cwd=tmp_path,
            timeout=30,
            check=False,
        )
        assert check.returncode == 0, (r, check.stdout, check.stderr)


# Tab completion -----------------------------------------------------------------------------------


class TestTabCompletion:
    """ "Tab completion covers task names, parameter names and choice values, and completes `Path`
    values as files." """

    ZESTFILE = """
        from pathlib import Path
        from typing import Literal
        from zest_testing import record

        def build(width: int = 32, effort: Literal["low", "high"] = "low", spec: Path = Path("spec.txt")):
            record("build")

        def lint():
            record("lint")
    """

    def test_task_names(self, project):
        project.zestfile(self.ZESTFILE)
        assert {"build", "lint"} <= _complete(project, "")
        narrowed = _complete(project, "bu")
        assert "build" in narrowed
        assert "lint" not in narrowed
        assert project.count("build") == 0

    def test_parameter_names(self, project):
        project.zestfile(self.ZESTFILE)
        found = _complete(project, "build", "wi")
        assert any(c.startswith("width") for c in found), found

    def test_choice_values(self, project):
        project.zestfile(self.ZESTFILE)
        assert {"low", "high"} <= _complete(project, "build", "effort=")

    def test_path_values_as_files(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("spec.txt", "spec")
        project.write("spec_old.txt", "old")
        project.write("notes.md", "notes")
        found = _complete(project, "build", "spec=sp")
        assert {"spec.txt", "spec_old.txt"} <= found
        assert "notes.md" not in found


# Questions and warnings ---------------------------------------------------------------------------


class TestWarnings:
    """ "Warnings go to stderr, start with `warning:`, and don't change the exit status." """

    # Two Zestfiles that define `width` with different types make Zest warn (see test_shared_parameters.py).
    def _conflicting(self, project):
        project.zestfile("""
            from zest import include, needs, parameter
            from zest_testing import record

            lib = include("lib")

            @parameter
            def width(n: int = 8) -> int:
                return n

            def top_task(width, dep=needs(lib.show)):
                record("top_task", width=width)
        """)
        project.zestfile(
            """
            from zest import parameter
            from zest_testing import record

            @parameter
            def width(n: str = "8") -> str:
                return n

            def show(width):
                record("lib.show", width=width)
        """,
            dir="lib",
        )

    def test_a_warning_goes_to_stderr_and_starts_with_warning(self, project):
        self._conflicting(project)
        r = project.zest("top_task", "width=4")
        lines = [l for l in r.err.splitlines() if l.startswith("warning:")]
        assert lines, r
        assert any("width" in l for l in lines), r
        assert not any(l.startswith("warning:") for l in r.out.splitlines()), r

    def test_a_warning_doesnt_change_the_exit_status(self, project):
        self._conflicting(project)
        r = project.zest("top_task", "width=4")
        assert r.ok, r
        assert project.count("top_task") == 1 and project.count("lib.show") == 1


class TestZestDoesntAskQuestions:
    """ "Zest doesn't ask questions while it runs. When something needs your decision, it stops with an
    error that says what to do." """

    def test_a_task_run_on_a_terminal_doesnt_wait_for_an_answer(self, project):
        """The `--force` refusal and `--cache --clear` are covered in TestForceFlag and TestCacheFlag; here, an
        ordinary failing run on a terminal ends by itself too, with an error."""
        project.zestfile("""
            from zest import needs

            def top(x: int):
                pass
        """)
        r = project.zest_tty("top", "x=oops", timeout=60, input="y\n")
        assert not r.ok, r
        assert re.search(r"error", r.out, re.IGNORECASE), r
