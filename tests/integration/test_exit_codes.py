"""Exit codes: 0 on success, 1 when a task fails, 2 for an error found before anything runs, and 130 after Ctrl-C.

The errors that are found before a run starts are the ones the guide lists under "Rules for outputs", the limits of
resources and the executors that a task needs.
"""

import textwrap


class TestBeforeAnythingRuns:
    """ "Zest checks these rules before running anything." """

    def test_two_tasks_that_write_the_same_file_exit_2(self, project):
        project.zestfile("""
            from zest import creates

            @creates("shared.txt")
            def one():
                open("shared.txt", "w").write("1")

            @creates("shared.txt")
            def two():
                open("shared.txt", "w").write("2")
        """)
        r = project.zest("one", "two")
        assert r.code == 2, r

    def test_two_tasks_that_modify_the_same_files_exit_2(self, project):
        project.write("rtl/a.sv", "module a;\n")
        project.zestfile("""
            from zest import modifies

            @modifies("rtl/*.sv")
            def one():
                pass

            @modifies("rtl/*.sv")
            def two():
                pass
        """)
        r = project.zest("one", "two")
        assert r.code == 2, r

    def test_a_task_that_needs_more_than_any_executor_has_exits_2(self, project):
        project.write("zest.local.toml", "[tool.zest]\nlocal-resources = { gpu = 0 }\n")
        project.zestfile("""
            from zest import uses

            @uses(gpu=1)
            def train():
                pass
        """)
        assert project.zest("train").code == 2

    def test_a_required_executor_that_is_not_in_use_exits_2(self, project):
        project.zestfile("""
            from zest import executor, runs_on

            executor("farm", submit="fake-farm --wait -- {command}")

            @runs_on("farm", required=True)
            def special():
                pass
        """)
        assert project.zest("special", "--on=local").code == 2


class TestAfterExecutionStarted:
    """A run that stops while the tasks are being run, which includes a restore that the restore rule stops."""

    def test_a_task_that_fails_exits_1(self, project):
        project.zestfile(
            textwrap.dedent("""
            def boom():
                raise RuntimeError("boom")
        """)
        )
        assert project.zest("boom").code == 1

    def test_a_restore_that_would_replace_a_file_zest_has_no_copy_of_is_a_failure_of_the_run_and_exits_1(self, project):
        project.zestfile("""
            from pathlib import Path
            from zest import creates

            @creates("gen/out.txt")
            def gen(spec: Path = Path("spec.txt")):
                target = spec.parent / "gen" / "out.txt"
                target.parent.mkdir(exist_ok=True)
                target.write_text(spec.read_text())
        """)
        project.write("spec.txt", "A")
        assert project.zest("gen").ok
        project.write("spec.txt", "B")
        assert project.zest("gen").ok
        project.write("spec.txt", "A")
        project.write("gen/out.txt", "my edits")
        assert project.zest("gen").code == 1
