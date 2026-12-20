"""Integration tests for docs/Zestfiles.md, `# Interactive tasks`.

Interactive runs need a terminal, so these tests use `project.zest_tty`, which types `input` into a
pseudo-terminal. The doc's `synth-tool --gui` is replaced by `fake-tool`.
"""

import os
import re
import signal
import termios
import time

SYNTH = """
    from pathlib import Path
    from zest import Interactive, Out, sh
    from zest_testing import record

    def synth(top: str = "soc", gui: Interactive = False, *, out: Out) -> Path:
        record("synth", top=top, gui=gui)
        mode = "gui" if gui else "batch"
        sh(t"fake-tool write {out}/netlist.v {mode}-{top}")
        return out / "netlist.v"
"""


class TestMarkingTasks:
    """ "Mark a task that is always interactive with `@interactive`. If a task has both a batch mode
    and an interactive mode, give it an `Interactive` parameter" """

    def test_interactive_decorator_runs_the_task(self, project):
        project.zestfile("""
            from zest import interactive
            from zest_testing import record

            @interactive
            def ui():
                record("ui")
                print("UI-OPENED")
        """)
        r = project.zest_tty("ui")
        assert r.ok, r
        assert "UI-OPENED" in r.out
        assert project.count("ui") == 1

    def test_interactive_parameter_batch_mode(self, project):
        """ "`zest synth` runs the batch mode" """
        project.zestfile(SYNTH)
        r = project.zest_tty("synth")
        assert r.ok, r
        assert [e["gui"] for e in project.events("synth")] == [False]
        assert (project.out_dir("synth") / "netlist.v").read_text() == "batch-soc"

    def test_interactive_parameter_interactive_mode(self, project):
        """ "`zest synth gui=true` opens the UI." """
        project.zestfile(SYNTH)
        r = project.zest_tty("synth", "gui=true")
        assert r.ok, r
        assert [e["gui"] for e in project.events("synth")] == [True]
        assert (project.out_dir("synth", "gui=true") / "netlist.v").read_text() == "gui-soc"


def _entries(project) -> list[str]:
    """The cache entries under `.zest/cache/`, as `<task id>/<key>`."""
    cache = project.root / ".zest" / "cache"
    return sorted(f"{p.parent.name}/{p.name}" for p in cache.glob("*/*"))


class TestNeverCached:
    """ "An interactive run: isn't cached or restored;" """

    def test_batch_mode_is_cached_as_usual(self, project):
        """ "`zest synth` runs the batch mode, which is cached as usual." """
        project.zestfile(SYNTH)
        assert project.zest_tty("synth").ok
        r = project.zest_tty("synth")
        assert r.ok, r
        assert project.count("synth") == 1
        assert "restored" in r.out

    def test_interactive_mode_runs_every_time(self, project):
        project.zestfile(SYNTH)
        assert project.zest_tty("synth", "gui=true").ok
        r = project.zest_tty("synth", "gui=true")
        assert r.ok, r
        assert project.count("synth") == 2
        assert "restored" not in r.out

    def test_interactive_decorator_runs_every_time(self, project):
        project.zestfile("""
            from pathlib import Path
            from zest import Out, interactive
            from zest_testing import record

            @interactive
            def ui(*, out: Out):
                record("ui")
                (out / "session.txt").write_text("session")
        """)
        for _ in range(3):
            r = project.zest_tty("ui")
            assert r.ok, r
            assert "restored" not in r.out
        assert project.count("ui") == 3

    def test_batch_run_is_not_restored_for_an_interactive_one(self, project):
        project.zestfile(SYNTH)
        assert project.zest_tty("synth").ok
        assert project.zest_tty("synth", "gui=true").ok
        assert project.count("synth") == 2

    def test_interactive_run_does_not_disturb_the_batch_cache(self, project):
        project.zestfile(SYNTH)
        assert project.zest_tty("synth").ok
        assert project.zest_tty("synth", "gui=true").ok
        r = project.zest_tty("synth")
        assert r.ok, r
        assert project.count("synth") == 2
        assert "restored" in r.out


class TestTerminalToItself:
    """ "has the terminal to itself. It starts once its dependencies are done. Other tasks keep running,
    but their output and the status line are held back until it finishes;" """

    def test_task_and_its_tools_are_attached_to_the_terminal(self, project):
        project.zestfile("""
            from zest import interactive, sh

            @interactive
            def ui():
                sh("fake-tool tty")
        """)
        r = project.zest_tty("ui")
        assert r.ok, r
        assert "stdin=tty stdout=tty" in r.out

    def test_task_can_read_what_the_person_types(self, project):
        project.zestfile("""
            from zest import interactive, sh

            @interactive
            def ui():
                sh("fake-tool ask 'colour?'")
        """)
        r = project.zest_tty("ui", input="blue\n")
        assert r.ok, r
        assert "colour?" in r.out
        assert "answer: blue" in r.out

    def test_starts_once_its_dependencies_are_done(self, project):
        project.zestfile("""
            import time
            from pathlib import Path
            from zest import Out, interactive, needs
            from zest_testing import record

            def prep(*, out: Out) -> Path:
                time.sleep(0.4)
                record("prep.done")
                return out

            @interactive
            def ui(p=needs(prep)):
                record("ui.start")
        """)
        r = project.zest_tty("ui")
        assert r.ok, r
        done = project.events("prep.done")[0]["time"]
        start = project.events("ui.start")[0]["time"]
        assert start >= done

    def test_other_tasks_keep_running_but_their_output_and_the_status_line_are_held_back(self, project):
        """`other` waits for the session to begin and the session waits for `other`, so the test passes only when
        `other` runs while the session has the terminal. `other` starts during the session, which is when a
        status line would be drawn."""
        project.zestfile(
            """
            from pathlib import Path
            from zest import interactive, needs
            from zest_testing import record, wait_for_file

            BEGUN = Path("@ROOT@/begun")
            DONE = Path("@ROOT@/done")

            def prep():
                wait_for_file(BEGUN)

            def other(p=needs(prep)):
                record("other.ran")
                print("OTHER-OUT", flush=True)
                DONE.touch()

            @interactive
            def ui():
                record("ui.start")
                print("UI-BEGIN", flush=True)
                BEGUN.touch()
                wait_for_file(DONE)
                print("UI-END", flush=True)
                record("ui.end")
            """.replace("@ROOT@", str(project.root))
        )
        r = project.zest_tty("ui", "other", "-j", "4")
        assert r.ok, r
        for marker in ["UI-BEGIN", "UI-END", "OTHER-OUT"]:
            assert marker in r.out, r
        begin, finish = r.out.index("UI-BEGIN"), r.out.index("UI-END")
        assert r.out.index("OTHER-OUT") > finish, "other's output waits until the session ends"
        assert "running:" not in r.out[begin:finish], "no status line while the session has the terminal"

    def test_the_terminal_is_typed_into_during_the_session_and_restored_after_it(self, project):
        project.zestfile(
            """
            from pathlib import Path
            from zest import interactive
            from zest_testing import record, wait_for_file

            @interactive
            def ui():
                record("ui.start")
                wait_for_file("@ROOT@/release")
            """.replace("@ROOT@", str(project.root))
        )
        modes = {}

        def during(master, proc):
            modes["before"] = termios.tcgetattr(master)
            project.wait_for_event("ui.start")
            time.sleep(0.2)
            modes["during"] = termios.tcgetattr(master)
            (project.root / "release").touch()
            proc.wait(timeout=60)
            modes["after"] = termios.tcgetattr(master)

        r = project.zest_tty("ui", during=during)
        assert r.ok, r
        wanted = termios.ICANON | termios.ECHO
        assert modes["before"][3] & wanted == wanted
        assert not modes["during"][3] & wanted, "typed characters reach the run at once and aren't echoed twice"
        assert modes["after"][3] == modes["before"][3]

    def test_ctrl_c_ends_the_run_and_its_tool_and_restores_the_terminal(self, project):
        project.zestfile("""
            from zest import interactive, sh

            @interactive
            def ui():
                sh("fake-tool sleep 60")
        """)
        modes = {}

        def during(master, proc):
            modes["before"] = termios.tcgetattr(master)
            tool = project.wait_for_event("fake-tool")
            modes["tool"] = tool["pid"]
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=60)
            modes["after"] = termios.tcgetattr(master)

        r = project.zest_tty("ui", during=during)
        assert r.code == 130, r
        assert modes["after"][3] == modes["before"][3]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(modes["tool"], 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("the tool of the interrupted session is still running")


class TestWithoutATerminal:
    """ "An interactive run doesn't need a terminal. A tool's UI opens in its own window, so you can
    start one from an editor. A tool that reads typed input gets none." """

    def test_runs_without_a_terminal(self, project):
        project.zestfile(SYNTH)
        r = project.zest("synth", "gui=true", input="")
        assert r.ok, r
        assert [e["gui"] for e in project.events("synth")] == [True]
        assert (project.out_dir("synth", "gui=true") / "netlist.v").read_text() == "gui-soc"

    def test_decorator_form_runs_without_a_terminal(self, project):
        project.zestfile("""
            from zest import interactive
            from zest_testing import record

            @interactive
            def ui():
                record("ui")
        """)
        r = project.zest("ui", input="")
        assert r.ok, r
        assert project.count("ui") == 1

    def test_a_tool_that_reads_input_gets_none(self, project):
        project.zestfile("""
            from zest import interactive, sh
            from zest_testing import record

            @interactive
            def ui():
                record("ui", answer=sh("fake-tool ask 'colour?'").out)
        """)
        r = project.zest("ui", input="blue\n")
        assert r.ok, r
        assert project.events("ui")[0]["answer"].splitlines()[-1] == "answer: "

    def test_the_output_of_the_run_is_shown(self, project):
        """The console holds output back only for a run that has the terminal."""
        project.zestfile("""
            from zest import interactive, sh

            @interactive
            def ui():
                print("PRINTED-BY-UI", flush=True)
                sh("fake-tool print FROM-THE-TOOL")
        """)
        r = project.zest("ui")
        assert r.ok, r
        assert "PRINTED-BY-UI" in r.out and "FROM-THE-TOOL" in r.out


class TestRequiredExecutorWithoutInteractiveCommand:
    """ "If the executor doesn't have one, they run locally" - except for a task that has to run on that executor
    (J42), which is an error before anything runs."""

    def test_the_run_is_an_error_and_nothing_runs(self, project):
        project.zestfile("""
            from zest import executor, interactive, runs_on
            from zest_testing import record

            executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}")

            @interactive
            @runs_on("farm", required=True)
            def ui():
                record("ui")
        """)
        r = project.zest_tty("ui")
        assert r.code == 2, r
        assert "ui" in r.out and "farm" in r.out, r
        assert project.count("ui") == 0 and project.count("fake-farm.submit") == 0


class TestPlan:
    """ "`--plan`" shows an interactive run and its dependants as runs, and runs nothing."""

    def test_the_plan_runs_an_interactive_run_and_its_dependants_although_everything_is_stored(self, project):
        project.zestfile(DOWNSTREAM)
        assert project.zest_tty("report").ok
        project.clear_events()
        r = project.zest_tty("report", "--plan")
        assert r.ok, r
        assert project.events() == [], "the plan runs nothing"
        lines = {name: next(l for l in r.out.splitlines() if name in l) for name in ("ui", "report")}
        assert "interactive" in lines["ui"], r.out
        assert "downstream-of-interactive" in lines["report"] or "interactive" in lines["report"], r.out
        assert "restored" not in r.out and "up to date" not in r.out, r.out


class TestOwnOutputDirectory:
    """ "gets its own output directory, because `gui=true` is one of its parameter values, so it doesn't
    overwrite the batch result;" """

    def test_directories_differ_and_the_name_is_a_hash(self, project):
        project.zestfile(SYNTH)
        batch = project.out_dir("synth")
        gui = project.out_dir("synth", "gui=true")
        assert batch != gui
        assert batch.parent == gui.parent
        assert re.fullmatch(r"[0-9a-f]{12}", gui.name), gui.name
        assert "gui=true" not in str(gui)

    def test_batch_result_is_not_overwritten(self, project):
        project.zestfile(SYNTH)
        assert project.zest_tty("synth").ok
        assert project.zest_tty("synth", "gui=true").ok
        assert (project.out_dir("synth") / "netlist.v").read_text() == "batch-soc"
        assert (project.out_dir("synth", "gui=true") / "netlist.v").read_text() == "gui-soc"


DOWNSTREAM = """
    from pathlib import Path
    from zest import Out, interactive, needs
    from zest_testing import record

    @interactive
    def ui():
        record("ui")

    def report(u=needs(ui), *, out: Out) -> Path:
        record("report")
        (out / "report.txt").write_text("report")
        return out / "report.txt"

    def gen(*, out: Out) -> Path:
        record("gen")
        (out / "gen.txt").write_text("gen")
        return out / "gen.txt"

    def control(g=needs(gen), *, out: Out) -> Path:
        record("control")
        (out / "control.txt").write_text("control")
        return out / "control.txt"
"""


class TestDownstreamIsNotCached:
    """ "stops caching downstream of it. In that invocation, every task that depends on the interactive
    run runs, and its results aren't stored, because Zest can't know what the person changed." """

    def test_dependants_run_every_time(self, project):
        project.zestfile(DOWNSTREAM)
        assert project.zest_tty("report").ok
        r = project.zest_tty("report")
        assert r.ok, r
        assert project.count("ui") == 2
        assert project.count("report") == 2

    def test_dependants_are_not_restored(self, project):
        project.zestfile(DOWNSTREAM)
        assert project.zest_tty("report").ok
        r = project.zest_tty("report")
        assert r.ok, r
        assert project.count("report") == 2, "the dependant ran again rather than being restored"
        assert not any("report" in l and "restored" in l for l in r.out.splitlines()), r.out

    def test_transitive_dependants_run_too(self, project):
        """ "every task that depends on the interactive run runs" - including through another task."""
        project.zestfile(
            DOWNSTREAM
            + """
    def final(r=needs(report), *, out: Out) -> Path:
        record("final")
        (out / "final.txt").write_text("final")
        return out / "final.txt"
"""
        )
        assert project.zest_tty("final").ok
        r = project.zest_tty("final")
        assert r.ok, r
        assert project.count("ui") == 2
        assert project.count("report") == 2
        assert project.count("final") == 2

    def test_control_task_without_an_interactive_dependency_is_cached(self, project):
        """The contrast: the same shape of graph, without an interactive task."""
        project.zestfile(DOWNSTREAM)
        assert project.zest_tty("control").ok
        assert project.zest_tty("control").ok
        assert project.count("control") == 1

    def test_dependants_of_the_interactive_parameter_run_every_time(self, project):
        project.zestfile(
            SYNTH.replace("import Interactive, Out, sh", "import Interactive, Out, needs, sh")
            + """
    def pack(netlist: Path = needs(synth), *, out: Out) -> Path:
        record("pack")
        (out / "pack.txt").write_text(netlist.read_text())
        return out / "pack.txt"
"""
        )
        assert project.zest_tty("pack", "gui=true").ok
        assert project.zest_tty("pack", "gui=true").ok
        assert project.count("pack") == 2

    def test_results_are_not_stored_for_a_later_invocation(self, project):
        """ "its results aren't stored" - a batch run afterwards doesn't pick up the results of the
        interactive invocation."""
        project.zestfile(
            SYNTH.replace("import Interactive, Out, sh", "import Interactive, Out, needs, sh")
            + """
    def pack(netlist: Path = needs(synth), *, out: Out) -> Path:
        record("pack", gui=netlist.read_text())
        (out / "pack.txt").write_text(netlist.read_text())
        return out / "pack.txt"
"""
        )
        assert project.zest_tty("pack", "gui=true").ok
        assert not _entries(project), "nothing downstream of the session was stored, and the session itself neither"
        assert project.zest_tty("pack").ok
        assert [e["gui"] for e in project.events("pack")] == ["gui-soc", "batch-soc"]
        assert (project.out_dir("pack") / "pack.txt").read_text() == "batch-soc"

    def test_a_run_that_doesnt_depend_on_the_session_is_stored(self, project):
        """The contrast of the test above: the same check finds the entries of a batch run."""
        project.zestfile(SYNTH)
        assert project.zest_tty("synth").ok
        assert _entries(project)


class TestDependenciesAreRestored:
    """ "The interactive run's own dependencies are restored from the cache as usual, so the UI opens
    quickly with the same inputs a batch run would use." """

    ZESTFILE = """
        from pathlib import Path
        from zest import Out, interactive, needs
        from zest_testing import record

        def gen(*, out: Out) -> Path:
            record("gen")
            (out / "gen.txt").write_text("data")
            return out / "gen.txt"

        @interactive
        def ui(g: Path = needs(gen)):
            record("ui", data=g.read_text())
    """

    def test_dependency_runs_once_across_interactive_runs(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest_tty("ui").ok
        r = project.zest_tty("ui")
        assert r.ok, r
        assert project.count("gen") == 1
        assert project.count("ui") == 2
        assert [e["data"] for e in project.events("ui")] == ["data", "data"]

    def test_restored_line_is_printed_for_the_dependency(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest_tty("ui").ok
        r = project.zest_tty("ui")
        assert any("gen" in l and "restored" in l for l in r.out.splitlines()), r.out

    def test_dependency_already_built_by_a_batch_run_is_reused(self, project):
        """ "the same inputs a batch run would use" """
        project.zestfile(self.ZESTFILE)
        assert project.zest_tty("gen").ok
        assert project.zest_tty("ui").ok
        assert project.count("gen") == 1

    def test_parameterised_dependency_is_restored(self, project):
        project.zestfile(
            SYNTH.replace("import Interactive, Out, sh", "import Interactive, Out, interactive, needs, sh")
            + """
    @interactive
    def view(netlist: Path = needs(synth, gui=False)):
        record("view", data=netlist.read_text())
"""
        )
        assert project.zest_tty("synth").ok
        r = project.zest_tty("view")
        assert r.ok, r
        assert project.count("synth") == 1
        assert project.events("view")[0]["data"] == "batch-soc"


class TestSessionChangesReachBatchRuns:
    """ "Interactive work gets back into the cached flow through the source tree. If a session changes
    a file that a batch task uses as an input, the next batch run picks up the change like any other
    edit." """

    ZESTFILE = """
        from pathlib import Path
        from zest import Out, interactive
        from zest_testing import record

        @interactive
        def edit_design():
            record("edit")
            Path("@ROOT@/design.sv").write_text("module edited;")

        def build(src: Path = Path("design.sv"), *, out: Out) -> Path:
            record("build")
            (out / "build.txt").write_text(src.read_text())
            return out / "build.txt"
    """

    def _setup(self, project):
        project.zestfile(self.ZESTFILE.replace("@ROOT@", str(project.root)))
        project.write("design.sv", "module original;")

    def test_next_batch_run_picks_up_the_change(self, project):
        self._setup(project)
        assert project.zest_tty("build").ok
        assert project.zest_tty("edit_design").ok
        r = project.zest_tty("build")
        assert r.ok, r
        assert project.count("build") == 2
        assert (project.out_dir("build") / "build.txt").read_text() == "module edited;"

    def test_without_a_session_the_batch_run_is_restored(self, project):
        """The contrast."""
        self._setup(project)
        assert project.zest_tty("build").ok
        assert project.zest_tty("build").ok
        assert project.count("build") == 1


class TestInteractiveVersusPlainBool:
    """ "Use `Interactive` rather than a plain `bool`. With a `bool`, the second `zest synth gui=true`
    would restore the first session's result instead of opening the UI." """

    def test_plain_bool_restores_the_second_run(self, project):
        project.zestfile(SYNTH.replace("gui: Interactive = False", "gui: bool = False"))
        assert project.zest_tty("synth", "gui=true").ok
        r = project.zest_tty("synth", "gui=true")
        assert r.ok, r
        assert project.count("synth") == 1
        assert "restored" in r.out

    def test_interactive_opens_the_ui_the_second_time(self, project):
        project.zestfile(SYNTH)
        assert project.zest_tty("synth", "gui=true").ok
        assert project.zest_tty("synth", "gui=true").ok
        assert [e["gui"] for e in project.events("synth")] == [True, True]
