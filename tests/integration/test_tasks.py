"""Integration tests for docs/Zestfiles.md, sections `# Zest` and `# Tasks`.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import os


class TestIntro:
    """ "Tasks can be discovered by running `zest` on its own." """

    def test_zest_alone_lists_tasks(self, project):
        project.zestfile('''
            from zest_testing import record

            def alpha():
                """First task."""
                record("alpha")

            def beta():
                """Second task."""
                record("beta")
        ''')
        r = project.zest()
        assert r.ok, r
        assert "alpha" in r.out and "First task." in r.out
        assert "beta" in r.out and "Second task." in r.out
        assert project.count("alpha") == 0 and project.count("beta") == 0


class TestTasksAreFunctions:
    """ "The core unit of work in a Zestfile is a task, which is an ordinary Python function defined
    in the Zestfile." (the `hello` example)"""

    def test_hello_example(self, project):
        project.zestfile('''
            def hello(name: str):
                """Say hello."""
                print(f"hello, {name}!")
        ''')
        r = project.zest("hello", "name=John")
        assert r.ok, r
        assert "hello, John!" in r.out


class TestWhatIsATask:
    """ "Only functions *defined* in a Zestfile are tasks. Functions whose names start with `_` are
    helpers rather than tasks, and functions imported from other modules aren't tasks of the Zestfile." """

    ZESTFILE = '''
        from zest_testing import record, wait_for_file

        def _helper():
            record("helper")
            return 1

        def real():
            """A real task."""
            record("real", helper=_helper())
    '''

    def test_defined_function_is_a_task(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("real")
        assert r.ok, r
        assert project.count("real") == 1

    def test_helpers_are_still_usable_from_tasks(self, project):
        """Functions whose names start with `_` are helpers rather than tasks."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("real").ok
        assert project.events("real")[0]["helper"] == 1

    def test_underscore_function_is_not_listed(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest()
        assert r.ok, r
        assert "real" in r.out
        assert "_helper" not in r.output

    def test_underscore_function_cannot_be_run_as_a_task(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("_helper")
        assert not r.ok, r
        assert project.count("helper") == 0

    def test_imported_function_is_not_listed(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest()
        assert r.ok, r
        assert "real" in r.out, "the task list itself must be shown"
        assert "wait_for_file" not in r.output
        assert "record" not in r.output.replace("recorded", "")

    def test_imported_function_cannot_be_run_as_a_task(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("wait_for_file")
        assert not r.ok, r


class TestSeveralTasks:
    """ "You can give any number of tasks on the command line. Zest runs them as one graph, so a
    dependency shared by two of the tasks runs only once." """

    ZESTFILE = """
        from zest import needs
        from zest_testing import record

        def shared():
            record("shared")
            return 5

        def one(x=needs(shared)):
            record("one", x=x)

        def two(x=needs(shared)):
            record("two", x=x)
    """

    def test_every_named_task_runs(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("one", "two")
        assert r.ok, r
        assert project.count("one") == 1
        assert project.count("two") == 1

    def test_shared_dependency_runs_once(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("one", "two")
        assert r.ok, r
        assert project.count("shared") == 1
        assert [e["x"] for e in project.events("one") + project.events("two")] == [5, 5]


class TestFailure:
    """ "A task fails if it raises an exception. Raise `TaskFailed("message")` to fail with a message
    and no traceback." """

    def test_exception_fails_the_task(self, project):
        project.zestfile("""
            from zest_testing import record

            def boom():
                record("boom")
                raise RuntimeError("kaboom-detail")
                record("after")
        """)
        r = project.zest("boom")
        assert not r.ok, r
        assert project.count("boom") == 1
        assert project.count("after") == 0

    def test_exception_shows_a_traceback(self, project):
        """The contrast with `TaskFailed`, which has "no traceback"."""
        # ASSUMPTION: an ordinary exception is reported with a Python traceback and its message.
        project.zestfile("""
            def boom():
                raise RuntimeError("kaboom-detail")
        """)
        r = project.zest("boom")
        assert not r.ok, r
        assert "kaboom-detail" in r.output
        assert "Traceback" in r.output

    def test_task_failed_fails_with_message_and_no_traceback(self, project):
        project.zestfile("""
            from zest import TaskFailed

            def check():
                raise TaskFailed("timing target not met")
        """)
        r = project.zest("check")
        assert not r.ok, r
        assert "timing target not met" in r.output
        assert "Traceback" not in r.output

    def test_task_failed_stops_the_task(self, project):
        project.zestfile("""
            from zest import TaskFailed
            from zest_testing import record

            def check():
                raise TaskFailed("nope")
                record("after")
        """)
        assert not project.zest("check").ok
        assert project.count("after") == 0


class TestReturnValues:
    """ "Zest doesn't print what a task returns. Return values are for the tasks that depend on it. To
    show something when a task runs, print it. To find the files a task built, use `--where`, which
    prints the task's output directory." """

    def test_return_value_is_not_printed(self, project):
        project.zestfile("""
            from zest_testing import record

            def value():
                record("value")
                return "SECRET-RETURN-123"
        """)
        r = project.zest("value")
        assert r.ok, r
        assert project.count("value") == 1
        assert "SECRET-RETURN-123" not in r.output

    def test_printed_text_is_shown(self, project):
        project.zestfile("""
            def talk():
                print("printed-text-456")
        """)
        r = project.zest("talk")
        assert r.ok, r
        assert "printed-text-456" in r.out

    def test_where_prints_the_output_directory(self, project):
        project.zestfile("""
            from zest import Out
            from pathlib import Path

            def build(*, out: Out) -> Path:
                (out / "result.txt").write_text("built")
                return out / "result.txt"
        """)
        assert project.zest("build").ok
        r = project.zest("build", "--where")
        assert r.ok, r
        assert len(r.out.strip().splitlines()) == 1 and os.path.isabs(r.out.strip()), r
        directory = project.path(r.out.strip())
        assert directory.is_dir()
        assert (directory / "result.txt").read_text() == "built"

    def test_where_does_not_run_the_task(self, project):
        project.zestfile("""
            from zest import Out
            from zest_testing import record

            def build(*, out: Out):
                record("build")
        """)
        r = project.zest("build", "--where")
        assert r.ok, r
        assert project.count("build") == 0
        # ...yet a directory is still printed.
        assert len(r.out.strip().splitlines()) == 1 and os.path.isabs(r.out.strip()), r
        assert r.out.strip() and "build" in r.out and "zest-out" in r.out, r
