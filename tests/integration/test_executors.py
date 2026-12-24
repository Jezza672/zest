"""docs/Zestfiles.md, "## Compute farms" (under "Running in parallel and on compute farms").

The doc's `farm-submit` is a placeholder; these tests use the stand-in `fake-farm`, which records
`fake-farm.submit` (options and command), `fake-farm.done` and `fake-farm.cancelled` events and runs
the command locally.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import re
import textwrap

ACTIVITY = textwrap.dedent("""
    import os, time
    from pathlib import Path
    from zest_testing import record, barrier, wait_for_file

    def _work(label, seconds=0.5):
        d = Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "active"
        d.mkdir(parents=True, exist_ok=True)
        mine = d / f"{label}-{os.getpid()}"
        mine.touch()
        n = len(list(d.iterdir()))
        time.sleep(seconds)
        n = max(n, len(list(d.iterdir())))
        mine.unlink()
        record("active", label=str(label), n=n)
""")

FARM = 'from zest import executor\nexecutor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}")\n'


def zestfile(project, body: str, dir="."):
    # `FARM + """..."""` bodies: dedent the indented part on its own.
    farm = FARM if body.startswith(FARM) else ""
    return project.zestfile(ACTIVITY + farm + textwrap.dedent(body[len(farm) :]), dir=dir)


def peak(project) -> int:
    return max(e["n"] for e in project.events("active"))


def command_text(event) -> str:
    command = event["command"]
    return command if isinstance(command, str) else " ".join(command)


class TestTemplate:
    """ "Most job schedulers have a submit command that waits for the job to finish, so an executor
    is usually just a command template." """

    def test_template_is_expanded_with_the_tasks_resources(self, project):
        """ "`submit="farm-submit --cpus {cpus} --mem {mem_gb}G --wait -- {command}"`\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, uses

            executor("farm", submit="fake-farm --cpus {cpus} --mem {mem_gb}G --wait -- {command}")

            @runs_on("farm")
            @uses(cpus=4, mem_gb=16)
            def job():
                record("job")
        """,
        )
        r = project.zest("job")
        assert r.ok, r
        (submit,) = project.events("fake-farm.submit")
        assert submit["options"] == ["--cpus", "4", "--mem", "16G", "--wait"]
        assert project.count("job") == 1

    def test_other_placeholders_are_the_tasks_uses_amounts(self, project):
        """ "`{command}` is the command that runs the task, and the other placeholders are the task's
        `@uses` amounts.\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, uses

            executor("farm", submit="fake-farm --licences {licence_a} --gpus {gpu} --wait -- {command}")

            @runs_on("farm")
            @uses(licence_a=2, gpu=1)
            def job():
                record("job")
        """,
        )
        r = project.zest("job")
        assert r.ok, r
        (submit,) = project.events("fake-farm.submit")
        assert submit["options"] == ["--licences", "2", "--gpus", "1", "--wait"]
        assert project.count("job") == 1

    def test_one_job_per_task(self, project):
        """ "A template executor submits one job per task\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, runs_on, each

            @runs_on("farm")
            def job(i: int = each(range(3))):
                record("job", i=i)
        """,
        )
        r = project.zest("job")
        assert r.ok, r
        assert project.count("fake-farm.submit") == 3
        assert sorted(e["i"] for e in project.events("job")) == [0, 1, 2]
        assert all(e["code"] == 0 for e in project.events("fake-farm.done"))

    def test_cpus_default_to_one(self, project):
        """ "each task uses one CPU unless it says otherwise" - so `{cpus}` is 1 for a task with no `@uses`."""
        zestfile(
            project,
            """
            from zest import executor, runs_on

            executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}")

            @runs_on("farm")
            def job():
                record("job")
        """,
        )
        r = project.zest("job")
        assert r.ok, r
        (submit,) = project.events("fake-farm.submit")
        assert submit["options"] == ["--cpus", "1", "--wait"]

    def test_the_submit_command_waits_and_its_exit_code_is_the_tasks(self, project):
        """ "a submit command that waits for the job to finish" - a failing job fails the task."""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, runs_on, TaskFailed

            @runs_on("farm")
            def job():
                record("job")
                raise TaskFailed("job went wrong")

            @runs_on("farm")
            def fine():
                record("fine")
        """,
        )
        bad = project.zest("job")
        assert not bad.ok, bad
        codes = [e["code"] for e in project.events("fake-farm.done")]
        assert codes and all(code != 0 for code in codes), codes
        good = project.zest("fine")
        assert good.ok, good

    def test_job_runs_the_task_it_was_given(self, project):
        """ "Each job calls back into Zest on the farm machine, which runs the task it was given\""""
        # The format of the job command isn't specified, so only what runs is checked.
        zestfile(
            project,
            FARM
            + """
            from zest import executor, runs_on

            @runs_on("farm")
            def job(n: int = 1):
                record("job", n=n)

            def other():
                record("other")
        """,
        )
        r = project.zest("job", "n=7")
        assert r.ok, r
        assert project.count("fake-farm.submit") == 1
        assert [e["n"] for e in project.events("job")] == [7]
        assert project.count("other") == 0

    def test_task_body_runs_inside_the_job(self, project):
        """ "An executor sends whole tasks to somewhere else to run\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, runs_on

            @runs_on("farm")
            def job():
                record("job")
        """,
        )
        assert project.zest("job").ok
        submit = project.events("fake-farm.submit")[0]
        body = project.events("job")[0]
        done = project.events("fake-farm.done")[0]
        assert submit["time"] <= body["time"] <= done["time"]

    def test_result_comes_back_to_a_local_dependant(self, project):
        """ "This needs a filesystem shared between your machine and the farm\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, runs_on, needs, Out

            @runs_on("farm")
            def produce(*, out: Out):
                (out / "data.txt").write_text("from the farm")
                return out / "data.txt"

            def consume(path=needs(produce)):
                record("consume", text=path.read_text(), absolute=path.is_absolute())
        """,
        )
        r = project.zest("consume")
        assert r.ok, r
        assert project.count("fake-farm.submit") == 1
        (event,) = project.events("consume")
        assert event["text"] == "from the farm"
        assert event["absolute"]


class TestChoosingTheExecutor:
    """ "Tasks run locally by default. `@runs_on("farm")` sets a task's default executor. The
    `executor` setting, or `--on` on the command line, chooses the executors for an invocation,
    instead of each task's default" """

    SOURCE = (
        FARM
        + """
        from zest import executor, runs_on

        @runs_on("farm")
        def farmed():
            record("farmed")

        def plain():
            record("plain")
    """
    )

    def test_tasks_run_locally_by_default(self, project):
        """ "Tasks run locally by default.\""""
        zestfile(project, self.SOURCE)
        r = project.zest("plain")
        assert r.ok, r
        assert project.count("plain") == 1
        assert project.count("fake-farm.submit") == 0

    def test_runs_on_sets_the_default_executor(self, project):
        """ "`@runs_on("farm")` sets a task's default executor\""""
        zestfile(project, self.SOURCE)
        r = project.zest("farmed")
        assert r.ok, r
        assert project.count("farmed") == 1
        assert project.count("fake-farm.submit") == 1

    def test_on_farm_overrides_for_one_invocation(self, project):
        """ "`--on=farm` ... chooses the executors for an invocation, instead of each task's default.\""""
        zestfile(project, self.SOURCE)
        r = project.zest("plain", "--on=farm")
        assert r.ok, r
        assert project.count("plain") == 1
        assert project.count("fake-farm.submit") == 1
        project.clear_events()
        assert project.zest("plain").ok
        assert project.count("fake-farm.submit") == 0

    def test_on_with_a_separate_value(self, project):
        """The flag table gives `--on <executors>`."""
        zestfile(project, self.SOURCE)
        r = project.zest("plain", "--on", "farm")
        assert r.ok, r
        assert project.count("fake-farm.submit") == 1

    def test_on_local_overrides_runs_on(self, project):
        """ "`--on=local` ... instead of each task's default.\""""
        zestfile(project, self.SOURCE)
        r = project.zest("farmed", "--on=local")
        assert r.ok, r
        assert project.count("farmed") == 1
        assert project.count("fake-farm.submit") == 0

    def test_on_applies_to_every_task_in_the_invocation(self, project):
        """ "`--on <executors>` Runs tasks with the given executors" (command-line table)."""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, needs

            def first():
                record("first")

            def second(f=needs(first)):
                record("second")
        """,
        )
        r = project.zest("second", "--on=farm")
        assert r.ok, r
        assert project.count("fake-farm.submit") == 2


class TestSourcesRunLocally:
    """ "Sources always run locally, because Zest needs their results to plan." """

    def test_source_is_not_sent_to_the_executor(self, project):
        """ "Sources always run locally\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, needs, source

            @source
            def tool_info():
                record("tool_info")
                return "v1"

            def job(info=needs(tool_info)):
                record("job", info=info)
        """,
        )
        r = project.zest("job", "--on=farm")
        assert r.ok, r
        assert project.count("tool_info") >= 1
        assert [e["info"] for e in project.events("job")] == ["v1"]
        submits = [command_text(e) for e in project.events("fake-farm.submit")]
        assert len(submits) == 1, submits
        assert not any(re.search(r"\btool_info\b", s) for s in submits)

    def test_runs_on_a_source_is_an_error(self, project):
        """ "`@runs_on` on a source is an error.\""""
        body = (
            FARM
            + """
            from zest import executor, runs_on, needs, source

            @source
            {decorator}
            def tool_info():
                record("tool_info")
                return "v1"

            def job(info=needs(tool_info)):
                record("job")
        """
        )
        zestfile(project, body.replace("{decorator}", '@runs_on("farm")'))
        r = project.zest("job")
        assert not r.ok, r
        assert project.count("job") == 0
        assert project.count("fake-farm.submit") == 0
        # Control: the same Zestfile without `@runs_on` on the source works.
        zestfile(project, body.replace("{decorator}", ""))
        ok = project.zest("job")
        assert ok.ok, ok
        assert project.count("job") == 1


class TestSeveralExecutors:
    """ "`--on=farm`, `--on=local,farm`, or `--on=all` for every executor, with `local` first. Zest puts
    each task on the first executor in the list that has room for it, so work spills from one to the
    next." """

    def test_local_first_spills_to_the_farm(self, project):
        """ "`--on=local,farm` ... work spills from one to the next.\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, each

            def work(i: int = each(range(2))):
                barrier("both", 2)
                record("work", i=i)
        """,
        )
        r = project.zest("work", "--on=local,farm", "-j", "1")
        assert r.ok, r
        assert project.count("work") == 2
        assert project.count("fake-farm.submit") == 1

    def test_local_first_stays_local_while_there_is_room(self, project):
        """ "Zest puts each task on the first executor in the list that has room for it\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, each

            def work(i: int = each(range(2))):
                barrier("both", 2)
                record("work", i=i)
        """,
        )
        r = project.zest("work", "--on=local,farm", "-j", "4")
        assert r.ok, r
        assert project.count("work") == 2
        assert project.count("fake-farm.submit") == 0

    def test_farm_first_spills_to_local(self, project):
        """ "the first executor in the list that has room for it\" - the order of the list matters."""
        zestfile(
            project,
            """
            from zest import executor, each

            executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=1)

            def work(i: int = each(range(2))):
                barrier("both", 2)
                record("work", i=i)
        """,
        )
        r = project.zest("work", "--on=farm,local", "-j", "4")
        assert r.ok, r
        assert project.count("work") == 2
        assert project.count("fake-farm.submit") == 1

    def test_on_farm_alone_sends_everything_to_the_farm(self, project):
        """ "`--on=farm`" - `local` isn't in the list, so no task runs on it."""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, each

            def work(i: int = each(range(3))):
                record("work", i=i)
        """,
        )
        r = project.zest("work", "--on=farm")
        assert r.ok, r
        assert project.count("work") == 3
        assert project.count("fake-farm.submit") == 3

    def test_all_uses_every_executor(self, project):
        """ "`--on=all` for every executor, with `local` first.\""""
        zestfile(
            project,
            """
            from zest import executor, each

            executor("farm_a", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=1)
            executor("farm_b", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=1)

            def work(i: int = each(range(3))):
                barrier("three", 3)
                record("work", i=i)
        """,
        )
        r = project.zest("work", "--on=all", "-j", "1")
        assert r.ok, r
        assert project.count("work") == 3
        assert project.count("fake-farm.submit") == 2

    def test_all_puts_local_first(self, project):
        """ "`--on=all` for every executor, with `local` first.\" - with room locally, nothing is submitted."""
        zestfile(
            project,
            FARM
            + """
            from zest import executor

            def work():
                record("work")
        """,
        )
        r = project.zest("work", "--on=all")
        assert r.ok, r
        assert project.count("work") == 1
        assert project.count("fake-farm.submit") == 0

    def test_the_executor_setting_is_the_same_as_on(self, project):
        """ "The `executor` setting, or `--on` on the command line, chooses the executors\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, each

            def work(i: int = each(range(2))):
                barrier("both", 2)
                record("work", i=i)
        """,
        )
        project.write("pyproject.toml", '[tool.zest]\nexecutor = ["local", "farm"]\ncpus = 1\n')
        r = project.zest("work")
        assert r.ok, r
        assert project.count("work") == 2
        assert project.count("fake-farm.submit") == 1


class TestRequired:
    """ "`@runs_on("farm", required=True)` is for tasks that only work on certain executors. They run
    only on those, whatever `--on` says. If none of them is in use, Zest reports an error before
    anything runs." """

    SOURCE = (
        FARM
        + """
        from zest import executor, runs_on

        @runs_on("farm", required=True)
        def special():
            record("special")

        def plain():
            record("plain")
    """
    )

    def test_runs_on_the_listed_executor_whatever_on_says(self, project):
        """ "They run only on those, whatever `--on` says.\""""
        zestfile(project, self.SOURCE)
        r = project.zest("special", "plain", "--on=local,farm")
        assert r.ok, r
        assert project.count("special") == 1 and project.count("plain") == 1
        (submit,) = project.events("fake-farm.submit")
        assert submit["time"] <= project.events("special")[0]["time"]
        assert project.count("fake-farm.done") == 1

    def test_all_includes_the_required_executor(self, project):
        """ "They run only on those, whatever `--on` says.\""""
        zestfile(project, self.SOURCE)
        r = project.zest("special", "--on=all")
        assert r.ok, r
        assert project.count("special") == 1
        assert project.count("fake-farm.submit") == 1

    def test_error_before_anything_runs_if_none_is_in_use(self, project):
        """ "If none of them is in use, Zest reports an error before anything runs.\""""
        zestfile(project, self.SOURCE)
        r = project.zest("plain", "special", "--on=local")
        assert not r.ok, r
        assert project.count("special") == 0
        assert project.count("plain") == 0
        assert project.count("fake-farm.submit") == 0
        # Control: with the farm in use, the same invocation runs both.
        ok = project.zest("plain", "special", "--on=local,farm")
        assert ok.ok, ok
        assert project.count("special") == 1 and project.count("plain") == 1

    def test_a_task_that_isnt_required_runs_wherever_on_says(self, project):
        """ "They run only on those\" - only `required=True` tasks are pinned; `@runs_on("farm")` alone is a default."""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, runs_on

            @runs_on("farm")
            def farmed():
                record("farmed")
        """,
        )
        r = project.zest("farmed", "--on=local")
        assert r.ok, r
        assert project.count("farmed") == 1
        assert project.count("fake-farm.submit") == 0


class TestExecutorResources:
    """ "An executor can also say what it has, in the same terms as `@uses`, for example
    `executor("bighost", ..., cpus=64, mem_gb=256)`. Zest then only gives it tasks that fit in what it
    has left. A resource an executor doesn't list is unlimited on it." """

    def test_tasks_only_fit_in_what_is_left(self, project):
        """ "Zest then only gives it tasks that fit in what it has left.\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, uses, each

            executor("bighost", submit="fake-farm --cpus {cpus} --wait -- {command}", mem_gb=16)

            @runs_on("bighost")
            @uses(mem_gb=8)
            def job(i: int = each(range(4))):
                _work(i)
        """,
        )
        r = project.zest("job", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 4
        assert peak(project) == 2

    def test_declared_cpus_limit_the_executor(self, project):
        """ "for example `executor("bighost", ..., cpus=64, mem_gb=256)`\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, uses, each

            executor("bighost", submit="fake-farm --cpus {cpus} --wait -- {command}", cpus=4)

            @runs_on("bighost")
            @uses(cpus=2)
            def job(i: int = each(range(4))):
                _work(i)
        """,
        )
        r = project.zest("job", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 4
        assert peak(project) == 2

    def test_an_unlisted_resource_is_unlimited(self, project):
        """ "A resource an executor doesn't list is unlimited on it.\" - and `-j` limits local tasks only."""
        zestfile(
            project,
            """
            from zest import executor, runs_on, uses, each

            executor("bighost", submit="fake-farm --cpus {cpus} --wait -- {command}", mem_gb=16)

            @runs_on("bighost")
            @uses(cpus=8)
            def job(i: int = each(range(3))):
                barrier("three", 3)
                record("job", i=i)
        """,
        )
        r = project.zest("job", "-j", "1")
        assert r.ok, r
        assert project.count("job") == 3


class TestInteractiveOnAFarm:
    """ "Interactive runs use the executor's `interactive` command. If the executor doesn't have one,
    they run locally." """

    WITH = """
        from zest import executor, runs_on, interactive

        executor("farm",
                 submit="fake-farm --cpus {cpus} --wait -- {command}",
                 interactive="fake-farm --interactive --cpus {cpus} -- {command}")

        @interactive
        @runs_on("farm")
        def ui():
            record("ui")
    """

    WITHOUT = """
        from zest import executor, runs_on, interactive

        executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}")

        @interactive
        @runs_on("farm")
        def ui():
            record("ui")
    """

    def test_interactive_run_uses_the_interactive_command(self, project):
        """ "Interactive runs use the executor's `interactive` command.\""""
        zestfile(project, self.WITH)
        r = project.zest_tty("ui")
        assert r.ok, r
        (submit,) = project.events("fake-farm.submit")
        assert "--interactive" in submit["options"]
        assert "--wait" not in submit["options"]
        assert project.count("ui") == 1

    def test_interactive_parameter_selects_the_interactive_command(self, project):
        """ "Interactive runs use the executor's `interactive` command.\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, Interactive

            executor("farm",
                     submit="fake-farm --cpus {cpus} --wait -- {command}",
                     interactive="fake-farm --interactive --cpus {cpus} -- {command}")

            @runs_on("farm")
            def synth(gui: Interactive = False):
                record("synth", gui=gui)
        """,
        )
        batch = project.zest("synth")
        assert batch.ok, batch
        assert "--wait" in project.events("fake-farm.submit")[0]["options"]
        project.clear_events()
        gui = project.zest_tty("synth", "gui=true")
        assert gui.ok, gui
        assert "--interactive" in project.events("fake-farm.submit")[0]["options"]

    def test_without_an_interactive_command_it_runs_locally(self, project):
        """ "If the executor doesn't have one, they run locally.\""""
        zestfile(project, self.WITHOUT)
        r = project.zest_tty("ui")
        assert r.ok, r
        assert project.count("ui") == 1
        assert project.count("fake-farm.submit") == 0


class TestMaxJobsAndPools:
    """ "`max_jobs` limits how many tasks [an executor] has at once" and "Pools such as licences are
    shared by all executors." """

    def test_max_jobs_limits_the_executor(self, project):
        """ "`max_jobs` limits how many tasks it has at once\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, each

            executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=2)

            @runs_on("farm")
            def job(i: int = each(range(5))):
                barrier("pair", 2)
                _work(i)
        """,
        )
        r = project.zest("job", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 5
        assert peak(project) == 2

    def test_max_jobs_doesnt_count_local_tasks(self, project):
        """ "`max_jobs` limits how many tasks it has at once\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, each

            executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=1)

            def local_job(i: int = each(range(3))):
                barrier("local_three", 3)
                record("local_job", i=i)
        """,
        )
        r = project.zest("local_job", "-j", "8")
        assert r.ok, r
        assert project.count("local_job") == 3
        assert project.count("fake-farm.submit") == 0

    def test_each_executor_has_its_own_limit(self, project):
        """ "`max_jobs` limits how many tasks it has at once\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on

            executor("farm_a", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=1)
            executor("farm_b", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=1)

            @runs_on("farm_a")
            def on_a():
                barrier("both", 2)
                record("on_a")

            @runs_on("farm_b")
            def on_b():
                barrier("both", 2)
                record("on_b")
        """,
        )
        r = project.zest("on_a", "on_b", "-j", "8")
        assert r.ok, r
        assert project.count("on_a") == 1 and project.count("on_b") == 1
        assert project.count("fake-farm.submit") == 2

    def test_a_pool_is_shared_by_all_executors(self, project):
        """ "Pools such as licences are shared by all executors.\""""
        zestfile(
            project,
            """
            from zest import executor, runs_on, uses, pools

            executor("farm_a", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=4)
            executor("farm_b", submit="fake-farm --cpus {cpus} --wait -- {command}", max_jobs=4)
            pools(licence_a=1)

            @runs_on("farm_a")
            @uses(licence_a=1)
            def on_a():
                _work("a")

            @runs_on("farm_b")
            @uses(licence_a=1)
            def on_b():
                _work("b")

            @uses(licence_a=1)
            def here():
                _work("local")
        """,
        )
        r = project.zest("on_a", "on_b", "here", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 3
        assert peak(project) == 1


class TestCancel:
    """ "Ctrl-C cancels running jobs." """

    def test_ctrl_c_cancels_the_job(self, project):
        """ "Ctrl-C cancels running jobs.\""""
        zestfile(
            project,
            FARM
            + """
            from zest import executor, runs_on

            @runs_on("farm")
            def hold():
                record("held")
                wait_for_file(Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "never-created")
                record("hold-finished")
        """,
        )
        running = project.start("hold")
        project.wait_for_event("held", timeout=20)
        running.interrupt()
        r = running.wait(timeout=60)
        assert r.code == 130, r
        project.wait_for_event("fake-farm.cancelled", timeout=20)
        assert project.count("hold-finished") == 0


class TestPythonExecutor:
    """ "For anything a template can't express, write an executor in Python: `submit(command, resources)
    -> Job` (optional `submit_interactive`, optional `close()`), and a `Job` with `wait() -> int` and
    `cancel()`, registered as `executor("farm", Farm(), max_jobs=500)`." """

    SOURCE = """
        import subprocess
        from zest import executor, runs_on, uses, interactive, TaskFailed

        class _Job:
            def __init__(self, proc):
                self.proc = proc

            def wait(self) -> int:
                return self.proc.wait()

            def cancel(self) -> None:
                record("py.cancel")
                self.proc.terminate()

        class _Executor:
            def submit(self, command, resources):
                record("py.submit", command_is_list=isinstance(command, list),
                       resources=dict(resources))
                return _Job(subprocess.Popen(command))
            EXTRA

        executor("py", _Executor()EXECUTOR_ARGS)

        @runs_on("py")
        @uses(cpus=4, mem_gb=16)
        def job():
            record("job")

        @runs_on("py")
        def failing():
            record("failing")
            raise TaskFailed("job failed")

        @runs_on("py")
        def hold():
            record("held")
            wait_for_file(Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "never-created")
            record("hold-finished")
    """

    CLOSE = """
            def close(self):
                record("py.close")
    """

    INTERACTIVE = """
            def submit_interactive(self, command, resources):
                record("py.submit_interactive", resources=dict(resources))
                return _Job(subprocess.Popen(command))
    """

    def source(self, extra="", args=""):
        return self.SOURCE.replace("            EXTRA", extra.strip("\n")).replace("EXECUTOR_ARGS", args)

    def test_submit_receives_the_command_and_resources(self, project):
        """ "`submit(self, command: list[str], resources: dict[str, int]) -> Job`\""""
        zestfile(project, self.source())
        r = project.zest("job")
        assert r.ok, r
        (submit,) = project.events("py.submit")
        assert submit["command_is_list"]
        assert submit["resources"]["cpus"] == 4
        assert submit["resources"]["mem_gb"] == 16
        assert project.count("job") == 1

    def test_exit_code_is_reported(self, project):
        """ "`def wait(self) -> int: ...      # blocks until the job ends, and returns its exit code`\""""
        zestfile(project, self.source())
        r = project.zest("failing")
        assert not r.ok, r
        assert project.count("failing") == 1
        ok = project.zest("job")
        assert ok.ok, ok

    def test_cancel(self, project):
        """ "`def cancel(self) -> None` with Ctrl-C ("Ctrl-C cancels running jobs.")"""
        zestfile(project, self.source())
        running = project.start("hold")
        project.wait_for_event("held", timeout=20)
        running.interrupt()
        r = running.wait(timeout=60)
        assert r.code == 130, r
        project.wait_for_event("py.cancel", timeout=20)
        assert project.count("hold-finished") == 0

    def test_close_is_called_when_the_invocation_ends(self, project):
        """ "`def close(self) -> None: ...    # optional; called when the invocation ends`\""""
        zestfile(project, self.source(self.CLOSE))
        r = project.zest("job")
        assert r.ok, r
        assert project.count("py.submit") == 1
        (closed,) = project.events("py.close")
        assert closed["time"] >= project.events("job")[0]["time"]

    def test_close_is_called_once_for_many_tasks(self, project):
        """ "called when the invocation ends\" - not after each job."""
        zestfile(
            project,
            self.source(self.CLOSE)
            + """
        from zest import each

        @runs_on("py")
        def many(i: int = each(range(3))):
            record("many", i=i)
        """,
        )
        r = project.zest("many")
        assert r.ok, r
        assert project.count("py.submit") == 3
        assert project.count("py.close") == 1
        assert project.events("py.close")[0]["time"] >= max(e["time"] for e in project.events("many"))

    def test_close_is_called_when_a_task_failed(self, project):
        """ "called when the invocation ends\""""
        zestfile(project, self.source(self.CLOSE))
        r = project.zest("failing")
        assert not r.ok, r
        assert project.count("py.close") == 1

    def test_the_executor_works_without_close(self, project):
        """ "`def close(self) -> None: ...    # optional`\""""
        zestfile(project, self.source())
        r = project.zest("job")
        assert r.ok, r
        assert project.count("job") == 1

    def test_max_jobs_applies_to_a_python_executor(self, project):
        """`executor("farm", Farm(), max_jobs=500)` - `max_jobs` limits how many tasks it has at once."""
        zestfile(
            project,
            self.source(args=", max_jobs=2")
            + """
        from zest import each

        @runs_on("py")
        def many(i: int = each(range(5))):
            _work(i)
        """,
        )
        r = project.zest("many", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 5
        assert peak(project) == 2

    def test_waits_from_different_jobs_block_at_the_same_time(self, project):
        """ "Zest calls `wait` from its own threads, so a simple executor doesn't have to deal with
        concurrency." - two jobs waiting at once don't hold each other up."""
        zestfile(
            project,
            self.source()
            + """
        from zest import each

        @runs_on("py")
        def pair(i: int = each(range(2))):
            barrier("pair", 2)
            record("pair", i=i)
        """,
        )
        r = project.zest("pair", "-j", "1")
        assert r.ok, r
        assert project.count("pair") == 2
        assert project.count("py.submit") == 2

    def test_declared_resources_apply_to_a_python_executor(self, project):
        """ "An executor can also say what it has\" - `executor("bighost", ..., cpus=64, mem_gb=256)`."""
        zestfile(
            project,
            self.source(args=", mem_gb=16")
            + """
        from zest import each

        @runs_on("py")
        @uses(mem_gb=8)
        def many(i: int = each(range(4))):
            _work(i)
        """,
        )
        r = project.zest("many", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 4
        assert peak(project) == 2

    def test_interactive_runs_use_submit_interactive(self, project):
        """ "Interactive runs use the executor's `interactive` command or `submit_interactive`.\""""
        zestfile(
            project,
            self.source(self.INTERACTIVE)
            + """
        @interactive
        @runs_on("py")
        def ui():
            record("ui")
        """,
        )
        r = project.zest_tty("ui")
        assert r.ok, r
        assert project.count("py.submit_interactive") == 1
        assert project.count("py.submit") == 0
        assert project.count("ui") == 1

    def test_interactive_runs_locally_without_submit_interactive(self, project):
        """ "If the executor doesn't have one, they run locally.\""""
        zestfile(
            project,
            self.source()
            + """
        @interactive
        @runs_on("py")
        def ui():
            record("ui")
        """,
        )
        r = project.zest_tty("ui")
        assert r.ok, r
        assert project.count("ui") == 1
        assert project.count("py.submit") == 0


class TestExecutorNamesInIncludedZestfiles:
    """ "An executor name means the executor of the nearest Zestfile that declares it: the task's own Zestfile,
    then the Zestfiles that include it, then the project's Zestfile." """

    ROOT = """
        from zest import executor, include, runs_on

        executor("farm", submit="fake-farm --queue root --wait -- {command}")
        lib = include("lib")

        @runs_on("farm")
        def top():
            record("top")
    """

    LIB_WITH_FARM = """
        from zest import executor, runs_on

        executor("farm", submit="fake-farm --queue lib --wait -- {command}")

        @runs_on("farm")
        def inner():
            record("inner")
    """

    LIB_WITHOUT_FARM = """
        from zest import runs_on

        @runs_on("farm")
        def inner():
            record("inner")
    """

    @staticmethod
    def _queues(project):
        return sorted(e["options"][1] for e in project.events("fake-farm.submit"))

    def test_each_zestfile_uses_the_executor_it_declares(self, project):
        project.zestfile(ACTIVITY + textwrap.dedent(self.ROOT))
        project.zestfile(ACTIVITY + textwrap.dedent(self.LIB_WITH_FARM), dir="lib")
        r = project.zest("top", "lib.inner")
        assert r.ok, r
        assert self._queues(project) == ["lib", "root"]
        assert project.count("inner") == 1 and project.count("top") == 1

    def test_an_included_zestfile_without_the_executor_uses_the_one_that_includes_it(self, project):
        project.zestfile(ACTIVITY + textwrap.dedent(self.ROOT))
        project.zestfile(ACTIVITY + textwrap.dedent(self.LIB_WITHOUT_FARM), dir="lib")
        r = project.zest("lib.inner")
        assert r.ok, r
        assert self._queues(project) == ["root"]
        assert project.count("inner") == 1

    def test_a_name_that_no_zestfile_in_sight_declares_is_an_error_before_anything_runs(self, project):
        project.zestfile(ACTIVITY + textwrap.dedent("from zest import include\nlib = include('lib')\n"))
        project.zestfile(ACTIVITY + textwrap.dedent(self.LIB_WITHOUT_FARM), dir="lib")
        r = project.zest("lib.inner")
        assert not r.ok, r
        assert "farm" in r.output, r
        assert project.count("inner") == 0


class TestPlaceholdersOfEveryExecutorInUse:
    """ "A task has to use every resource that the template of each executor it may go to has a placeholder for,
    even when an earlier executor in `--on` could run it without, so that the error shows before anything runs." """

    def test_a_placeholder_the_task_doesnt_fill_is_an_error_before_anything_runs(self, project):
        zestfile(
            project,
            """
            from zest import executor

            executor("farm", submit="fake-farm --mem {mem_gb}G --wait -- {command}")

            def job():
                record("job")
        """,
        )
        r = project.zest("job", "--on=local,farm")
        assert r.code == 2, r
        assert "mem_gb" in r.output, r
        assert project.count("job") == 0
        assert project.zest("job").ok
