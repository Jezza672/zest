"""docs/Zestfiles.md, "## Parallel jobs" (under "Running in parallel and on compute farms").

Concurrency is proved with `barrier` (it only passes if the callers run at the same time). Limits
are proved by a task helper, `_work`, that records how many sibling tasks were active while it ran:
every running task leaves one file in a shared directory.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import textwrap

ACTIVITY = textwrap.dedent("""
    import os, time
    from pathlib import Path
    from zest_testing import record, barrier, wait_for_file

    def _work(label, seconds=0.4):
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


def zestfile(project, body: str, dir="."):
    return project.zestfile(ACTIVITY + textwrap.dedent(body), dir=dir)


def peak(project) -> int:
    """The most tasks that were ever active at once, as seen by the tasks themselves."""
    return max(e["n"] for e in project.events("active"))


def read_available(running, seconds: float) -> str:
    """Whatever a background `zest` has written to stdout within `seconds`, without waiting for it to exit."""
    import os
    import select
    import time

    fd = running.proc.stdout.fileno()
    text = ""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.05)
        if ready:
            data = os.read(fd, 65536)
            if not data:
                break
            text += data.decode(errors="replace")
    return text


def read_until(running, needle: str, seconds: float = 20) -> str:
    """Read stdout of a background `zest` until `needle` appears (or `seconds` pass)."""
    import time

    text = ""
    deadline = time.monotonic() + seconds
    while needle not in text and time.monotonic() < deadline:
        text += read_available(running, 0.2)
    return text


class TestCpuBudget:
    """ "Each task uses one CPU unless it says otherwise. Local tasks can use all of the machine's CPUs
    between them; `-j 16` limits them to 16." """

    def test_by_default_tasks_may_use_all_the_machines_cpus(self, project):
        """ "Local tasks can use all of the machine's CPUs between them\""""
        # ASSUMPTION: the machine running the tests has at least 2 CPUs (already assumed for the pytest plugin).
        zestfile(
            project,
            """
            from zest import each

            def work(i: int = each(range(2))):
                barrier("two", 2)
                record("work", i=i)
        """,
        )
        r = project.zest("work")
        assert r.ok, r
        assert project.count("work") == 2

    def test_the_cpus_setting_is_the_same_as_j(self, project):
        """ "`-j` ... This is the `cpus` setting.\" (Settings are covered in test_settings.py.)"""
        zestfile(
            project,
            """
            from zest import each

            def work(i: int = each(range(4))):
                _work(i, 0.3)
        """,
        )
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")
        r = project.zest("work")
        assert r.ok, r
        assert project.count("active") == 4
        assert peak(project) == 1

    def test_j_allows_that_many_tasks_at_once(self, project):
        """ "`-j 16` lets local tasks use 16 CPUs in total\""""
        zestfile(
            project,
            """
            from zest import each

            def work(i: int = each(range(3))):
                barrier("three", 3)
                record("work", i=i)
        """,
        )
        r = project.zest("work", "-j", "3")
        assert r.ok, r
        assert project.count("work") == 3

    def test_j_is_a_limit(self, project):
        """ "`-j 16` lets local tasks use 16 CPUs in total, and each task uses one CPU\""""
        zestfile(
            project,
            """
            from zest import each

            def work(i: int = each(range(6))):
                _work(i)
        """,
        )
        r = project.zest("work", "-j", "2")
        assert r.ok, r
        assert project.count("active") == 6
        assert peak(project) <= 2

    def test_j_1_runs_one_task_at_a_time(self, project):
        """ "each task uses one CPU unless it says otherwise\""""
        zestfile(
            project,
            """
            from zest import each

            def work(i: int = each(range(3))):
                _work(i, 0.2)
        """,
        )
        r = project.zest("work", "-j", "1")
        assert r.ok, r
        assert project.count("active") == 3
        assert peak(project) == 1

    def test_task_runs_as_soon_as_its_dependencies_are_done(self, project):
        """ "Zest runs each task as soon as its dependencies are done, up to the limits you set.\""""
        zestfile(
            project,
            """
            from zest import needs

            def slow_root():
                time.sleep(0.1)
                record("slow_root")

            def quick_root():
                record("quick_root")

            def after_quick(q=needs(quick_root)):
                record("after_quick")
                wait_for_file(Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "go")

            def after_slow(s=needs(slow_root)):
                record("after_slow")

            def both(a=needs(after_quick), b=needs(after_slow)):
                pass
        """,
        )
        # after_quick holds until the test releases it, which it does only once after_slow has run:
        # that happens only if Zest started after_slow without waiting for after_quick.
        running = project.start("both", "-j", "4")
        project.wait_for_event("after_slow", timeout=15)
        (project.root.parent / "go").write_text("go")
        r = running.wait()
        assert r.ok, r


class TestUses:
    """ "Tasks declare what they use with `@uses`. Apart from `cpus`, the names mean nothing to
    Zest; it just counts." """

    def test_cpus_above_one_take_more_of_the_budget(self, project):
        """ "each task uses one CPU unless it says otherwise" - `@uses(cpus=4)` in a 4-CPU budget runs alone."""
        zestfile(
            project,
            """
            from zest import each, uses

            @uses(cpus=4)
            def wide(i: int = each(range(3))):
                _work(i, 0.2)
        """,
        )
        r = project.zest("wide", "-j", "4")
        assert r.ok, r
        assert project.count("active") == 3
        assert peak(project) == 1

    def test_cpus_share_the_budget(self, project):
        """ "`-j 16` lets local tasks use 16 CPUs in total" - two 2-CPU tasks fit a 4-CPU budget, three don't."""
        zestfile(
            project,
            """
            from zest import each, uses

            @uses(cpus=2)
            def pair(i: int = each(range(4))):
                _work(i)
        """,
        )
        r = project.zest("pair", "-j", "4")
        assert r.ok, r
        assert project.count("active") == 4
        assert peak(project) <= 2

    def test_cpus_still_default_to_one_next_to_wide_tasks(self, project):
        """ "each task uses one CPU unless it says otherwise\""""
        zestfile(
            project,
            """
            from zest import uses

            @uses(cpus=2)
            def wide():
                barrier("mix", 3)
                record("mix")

            def narrow_a():
                barrier("mix", 3)
                record("mix")

            def narrow_b():
                barrier("mix", 3)
                record("mix")
        """,
        )
        # 2 + 1 + 1 = 4 CPUs: all three fit at once only if the narrow tasks take one CPU each.
        r = project.zest("wide", "narrow_a", "narrow_b", "-j", "4")
        assert r.ok, r
        assert project.count("mix") == 3

    def test_names_other_than_cpus_just_count(self, project):
        """ "Apart from `cpus`, the names mean nothing to Zest; it just counts.\""""
        # ASSUMPTION: a resource that no `pools(...)` declares (`mem_gb`) doesn't limit or break anything.
        zestfile(
            project,
            """
            from zest import uses

            @uses(cpus=2, mem_gb=32)
            def big():
                record("big")
        """,
        )
        r = project.zest("big", "-j", "2")
        assert r.ok, r
        assert project.count("big") == 1


class TestPools:
    """ "So a limited resource, such as a tool licence, is simply another pool: `pools(licence_a=4)` ...
    `@uses(cpus=8, mem_gb=32, licence_a=1)`" """

    def test_a_pool_limits_the_tasks_that_use_it(self, project):
        """ "`pools(licence_a=4)` ... `licence_a=1`" - here a pool of 2, with plenty of CPUs."""
        zestfile(
            project,
            """
            from zest import each, uses, pools

            pools(licence_a=2)

            @uses(licence_a=1)
            def licensed(i: int = each(range(6))):
                _work(i)
        """,
        )
        r = project.zest("licensed", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 6
        assert peak(project) <= 2

    def test_a_pool_still_allows_that_many_at_once(self, project):
        """ "`pools(licence_a=4)`" - a pool of 2 lets two tasks run together."""
        zestfile(
            project,
            """
            from zest import each, uses, pools

            pools(licence_a=2)

            @uses(licence_a=1)
            def licensed(i: int = each(range(2))):
                barrier("two", 2)
                record("licensed")
        """,
        )
        r = project.zest("licensed", "-j", "8")
        assert r.ok, r
        assert project.count("licensed") == 2

    def test_a_pool_is_shared_between_different_tasks(self, project):
        """ "a limited resource, such as a tool licence, is simply another pool\""""
        zestfile(
            project,
            """
            from zest import uses, pools

            pools(licence_a=1)

            @uses(licence_a=1)
            def alpha():
                _work("alpha")

            @uses(licence_a=1)
            def beta():
                _work("beta")
        """,
        )
        r = project.zest("alpha", "beta", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 2
        assert peak(project) == 1

    def test_tasks_with_different_pools_dont_block_each_other(self, project):
        """ "it just counts" - separate pools are counted separately."""
        zestfile(
            project,
            """
            from zest import uses, pools

            pools(licence_a=1, licence_b=1)

            @uses(licence_a=1)
            def alpha():
                barrier("both", 2)
                record("pooled")

            @uses(licence_b=1)
            def beta():
                barrier("both", 2)
                record("pooled")
        """,
        )
        r = project.zest("alpha", "beta", "-j", "8")
        assert r.ok, r
        assert project.count("pooled") == 2

    def test_a_task_needs_its_pool_and_its_cpus(self, project):
        """ "`@uses(cpus=8, mem_gb=32, licence_a=1)`" - the CPU limit applies even when the pool has room."""
        zestfile(
            project,
            """
            from zest import each, uses, pools

            pools(licence_a=4)

            @uses(cpus=8, mem_gb=32, licence_a=1)
            def place_and_route(i: int = each(range(3))):
                _work(i, 0.2)
        """,
        )
        r = project.zest("place_and_route", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 3
        assert peak(project) == 1


class TestLocalResources:
    """ "Other limits on your own machine go in the `local-resources` setting ... `local-resources = {
    mem_gb = 16, gpu = 0 }`. A resource the machine doesn't list is unlimited on it, so `gpu = 0`
    keeps tasks that use a GPU off it." """

    def test_a_listed_resource_limits_local_tasks(self, project):
        """ "Other limits on your own machine go in the `local-resources` setting\""""
        zestfile(
            project,
            """
            from zest import each, uses

            @uses(mem_gb=8)
            def big(i: int = each(range(4))):
                _work(i)
        """,
        )
        project.write("zest.local.toml", "[tool.zest]\nlocal-resources = { mem_gb = 16, gpu = 0 }\n")
        r = project.zest("big", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 4
        assert peak(project) == 2

    def test_a_resource_the_machine_doesnt_list_is_unlimited(self, project):
        """ "A resource the machine doesn't list is unlimited on it\""""
        zestfile(
            project,
            """
            from zest import each, uses

            @uses(licence_b=100)
            def big(i: int = each(range(3))):
                barrier("three", 3)
                record("big", i=i)
        """,
        )
        project.write("zest.local.toml", "[tool.zest]\nlocal-resources = { mem_gb = 16, gpu = 0 }\n")
        r = project.zest("big", "-j", "8")
        assert r.ok, r
        assert project.count("big") == 3

    def test_gpu_zero_keeps_gpu_tasks_off_the_machine(self, project):
        """ "so `gpu = 0` keeps tasks that use a GPU off it.\" - with a farm to spill to, the GPU task goes there."""
        zestfile(
            project,
            """
            from zest import executor, runs_on, uses

            executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}")

            @uses(gpu=1)
            def train():
                record("train")

            def prep():
                record("prep")
        """,
        )
        project.write("zest.local.toml", "[tool.zest]\nlocal-resources = { gpu = 0 }\n")
        r = project.zest("train", "prep", "--on=local,farm")
        assert r.ok, r
        assert project.count("train") == 1 and project.count("prep") == 1
        (submit,) = project.events("fake-farm.submit")
        assert submit["time"] <= project.events("train")[0]["time"]
        assert project.count("fake-farm.done") == 1


class TestPoolsPerZestfile:
    """ "A pool's limit applies to the tasks of the Zestfile that declares it, but the amount in use is
    counted across the whole invocation. Say `cores/cpu` declares `pools(licence_a=6)` and `cores/gpu`
    declares `pools(licence_a=4)`. A `cores/gpu` task only starts if that keeps the number of licences
    in use at 4 or fewer, and a `cores/cpu` task if it keeps it at 6 or fewer." """

    ROOT = """
        from zest import include

        cpu = include("cores/cpu")
        gpu = include("cores/gpu")
    """

    CPU = """
        from zest import uses, pools

        pools(licence_a=6)

        @uses(licence_a=5)
        def hold():
            record("hold")
            Path(os.environ["ZEST_TEST_BARRIERS"]).parent.joinpath("hold-started").write_text("x")
            wait_for_file(Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "release")

        @uses(licence_a=1)
        def small():
            record("cpu-small")
    """

    GPU = """
        from zest import uses, pools, needs

        pools(licence_a=4)

        def pre():
            wait_for_file(Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "hold-started")

        @uses(licence_a=1)
        def job(p=needs(pre)):
            record("gpu-job")
    """

    def _setup(self, project):
        zestfile(project, self.ROOT)
        zestfile(project, self.CPU, dir="cores/cpu")
        zestfile(project, self.GPU, dir="cores/gpu")

    def test_the_use_is_counted_across_the_invocation_but_the_limit_is_the_tasks_own(self, project):
        """ "A `cores/gpu` task only starts if that keeps the number of licences in use at 4 or fewer,
        and a `cores/cpu` task if it keeps it at 6 or fewer.\""""
        self._setup(project)
        running = project.start("cpu.hold", "gpu.job", "-j", "8")
        project.wait_for_event("hold", timeout=20)
        # The cpu task took 5 licences, which its own limit of 6 allows. One more licence would be
        # 6 in use, so the gpu task (limit 4) has to wait, although the cpu limit would have allowed it.
        read_available(running, 1.5)
        assert project.count("gpu-job") == 0
        (project.root.parent / "release").write_text("go")
        r = running.wait()
        assert r.ok, r
        assert project.count("gpu-job") == 1
        assert project.events("gpu-job")[0]["time"] >= project.events("hold")[0]["time"]

    def test_the_cpu_limit_admits_what_the_gpu_limit_would_not(self, project):
        """ "a `cores/cpu` task if it keeps it at 6 or fewer.\" - a second cpu task fits next to the first one."""
        self._setup(project)
        running = project.start("cpu.hold", "cpu.small", "-j", "8")
        project.wait_for_event("hold", timeout=20)
        project.wait_for_event("cpu-small", timeout=20)
        (project.root.parent / "release").write_text("go")
        r = running.wait()
        assert r.ok, r

    def test_an_included_zestfile_takes_the_limit_from_the_one_that_includes_it(self, project):
        """ "An included Zestfile that uses a pool without declaring it takes the limit from the Zestfile
        that includes it.\""""
        zestfile(
            project,
            """
            from zest import include, pools

            pools(licence_a=2)

            lib = include("lib")
        """,
        )
        zestfile(
            project,
            """
            from zest import each, uses

            @uses(licence_a=1)
            def licensed(i: int = each(range(6))):
                _work(i)
        """,
            dir="lib",
        )
        r = project.zest("lib.licensed", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 6
        assert peak(project) <= 2

    def test_the_inherited_limit_still_lets_that_many_run_together(self, project):
        """ "takes the limit from the Zestfile that includes it\" - a limit of 2 admits two at once."""
        zestfile(
            project,
            """
            from zest import include, pools

            pools(licence_a=2)

            lib = include("lib")
        """,
        )
        zestfile(
            project,
            """
            from zest import each, uses

            @uses(licence_a=1)
            def licensed(i: int = each(range(2))):
                barrier("two", 2)
                record("licensed")
        """,
            dir="lib",
        )
        r = project.zest("lib.licensed", "-j", "8")
        assert r.ok, r
        assert project.count("licensed") == 2

    def test_a_pool_is_counted_across_zestfiles(self, project):
        """ "the amount in use is counted across the whole invocation\""""
        zestfile(
            project,
            """
            from zest import include, pools, uses

            pools(licence_a=1)

            lib = include("lib")

            @uses(licence_a=1)
            def here():
                _work("here")
        """,
        )
        zestfile(
            project,
            """
            from zest import uses

            @uses(licence_a=1)
            def there():
                _work("there")
        """,
            dir="lib",
        )
        r = project.zest("here", "lib.there", "-j", "8")
        assert r.ok, r
        assert project.count("active") == 2
        assert peak(project) == 1


class TestAmountsFromParameters:
    """ "`@uses(cpus=lambda jobs: jobs)          # amounts can depend on parameters`" """

    def test_amount_follows_the_parameter(self, project):
        """ "amounts can depend on parameters" - `jobs=4` fills a 4-CPU budget, so the points run one at a time."""
        zestfile(
            project,
            """
            from zest import each, uses, Unkeyed, Out

            @uses(cpus=lambda jobs: jobs)
            def synth(top: str = each(["a", "b", "c"]), jobs: Unkeyed[int] = 8, *, out: Out):
                _work(top, 0.2)
        """,
        )
        r = project.zest("synth", "jobs=4", "-j", "4")
        assert r.ok, r
        assert project.count("active") == 3
        assert peak(project) == 1

    def test_smaller_amount_lets_points_overlap(self, project):
        """ "amounts can depend on parameters" - `jobs=2` lets two points share a 4-CPU budget."""
        zestfile(
            project,
            """
            from zest import each, uses, Unkeyed, Out

            @uses(cpus=lambda jobs: jobs)
            def synth(top: str = each(["a", "b"]), jobs: Unkeyed[int] = 8, *, out: Out):
                barrier("two", 2)
                record("synth")
        """,
        )
        r = project.zest("synth", "jobs=2", "-j", "4")
        assert r.ok, r
        assert project.count("synth") == 2


class TestOutput:
    """ "While tasks run, Zest shows a live status line of what is running. The tasks you named on the
    command line show their output as it happens. When more than one of them is running, each line
    starts with the task's name and parameters. The other tasks stay quiet unless they fail, in which
    case their output is printed when they finish. Every task's output is in its log (`--log`)." """

    def test_named_task_output_is_shown(self, project):
        """ "The tasks you named on the command line show their output\""""
        zestfile(
            project,
            """
            from zest import needs

            def dep():
                print("DEP-NOISE")

            def top(d=needs(dep)):
                print("TOP-NOISE")
        """,
        )
        r = project.zest("top", "-j", "2")
        assert r.ok, r
        assert "TOP-NOISE" in r.output

    def test_named_task_output_is_shown_without_parallelism(self, project):
        """The rule no longer depends on `-j`: named tasks' output is shown with `-j 1` too."""
        zestfile(
            project,
            """
            def top():
                print("TOP-NOISE")
        """,
        )
        r = project.zest("top", "-j", "1")
        assert r.ok, r
        assert "TOP-NOISE" in r.output

    def test_dependency_output_is_not_shown(self, project):
        """ "The other tasks stay quiet unless they fail\""""
        zestfile(
            project,
            """
            from zest import needs

            def dep():
                record("dep")
                print("DEP-NOISE")

            def top(d=needs(dep)):
                print("TOP-NOISE")
        """,
        )
        r = project.zest("top", "-j", "2")
        assert r.ok, r
        assert project.count("dep") == 1
        assert "TOP-NOISE" in r.output
        assert "DEP-NOISE" not in r.output

    def test_dependency_output_is_not_shown_with_one_cpu_either(self, project):
        """ "The other tasks stay quiet unless they fail\" - also with `-j 1`, where the old rule applied no filter."""
        zestfile(
            project,
            """
            from zest import needs

            def dep():
                record("dep")
                print("DEP-NOISE")

            def top(d=needs(dep)):
                print("TOP-NOISE")
        """,
        )
        r = project.zest("top", "-j", "1")
        assert r.ok, r
        assert project.count("dep") == 1
        assert "TOP-NOISE" in r.output
        assert "DEP-NOISE" not in r.output

    def test_failing_task_output_is_shown_even_when_not_named(self, project):
        """ "The other tasks stay quiet unless they fail, in which case their output is printed when they finish.\""""
        zestfile(
            project,
            """
            from zest import needs, TaskFailed

            def good():
                print("GOOD-NOISE")

            def bad(g=needs(good)):
                print("BAD-NOISE")
                raise TaskFailed("bad broke")

            def top(b=needs(bad)):
                print("TOP-NOISE")
        """,
        )
        r = project.zest("top", "-j", "2")
        assert not r.ok, r
        assert "BAD-NOISE" in r.output
        assert "GOOD-NOISE" not in r.output
        assert "TOP-NOISE" not in r.output

    def test_every_tasks_output_is_in_its_log(self, project):
        """ "Every task's output is in its log (`--log`).\""""
        zestfile(
            project,
            """
            from zest import needs

            def dep():
                print("DEP-NOISE")

            def top(d=needs(dep)):
                print("TOP-NOISE")
        """,
        )
        assert project.zest("top", "-j", "2").ok
        dep_log = project.zest("dep", "--log")
        assert dep_log.ok, dep_log
        assert "DEP-NOISE" in dep_log.output
        top_log = project.zest("top", "--log")
        assert top_log.ok, top_log
        assert "TOP-NOISE" in top_log.output

    def test_named_task_output_streams_as_it_happens(self, project):
        """ "The tasks you named on the command line show their output as it happens.\""""
        zestfile(
            project,
            """
            def top():
                print("LIVE-LINE", flush=True)
                record("printed")
                wait_for_file(Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "release")
                print("LAST-LINE", flush=True)
        """,
        )
        running = project.start("top")
        project.wait_for_event("printed", timeout=20)
        seen = read_until(running, "LIVE-LINE", 15)
        assert "LIVE-LINE" in seen, seen  # shown while the task is still running
        assert running.proc.poll() is None
        (project.root.parent / "release").write_text("go")
        r = running.wait()
        assert r.ok, r
        assert "LAST-LINE" in seen + r.out

    def test_lines_are_prefixed_with_task_name_and_parameters_when_several_run(self, project):
        """ "When more than one of them is running, each line starts with the task's name and parameters.\""""
        zestfile(
            project,
            """
            from zest import each

            def work(i: int = each(range(2))):
                barrier("both", 2)
                for n in range(3):
                    print(f"OUT-{n}", flush=True)
                    time.sleep(0.05)
        """,
        )
        r = project.zest("work", "-j", "2")
        assert r.ok, r
        for i in (0, 1):
            lines = [l for l in r.output.splitlines() if "OUT-" in l and f"i={i}" in l]
            assert len(lines) == 3, r
            assert all(l.lstrip().startswith("work") for l in lines), lines
        assert len([l for l in r.output.splitlines() if "OUT-" in l]) == 6, r

    def test_failing_other_task_is_not_shown_until_it_finishes(self, project):
        """ "The other tasks stay quiet unless they fail, in which case their output is printed when they finish.\""""
        zestfile(
            project,
            """
            from zest import needs, TaskFailed

            def bad():
                print("BAD-LINE", flush=True)
                record("printed")
                wait_for_file(Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "release")
                raise TaskFailed("bad broke")

            def top(b=needs(bad)):
                record("top")
        """,
        )
        running = project.start("top", "-j", "2")
        project.wait_for_event("printed", timeout=20)
        early = read_available(running, 1.0)
        assert "BAD-LINE" not in early, early
        (project.root.parent / "release").write_text("go")
        r = running.wait()
        assert not r.ok, r
        assert "BAD-LINE" in early + r.out + r.err
        assert project.count("top") == 0


class TestLiveStatusLine:
    """ "While tasks run, Zest shows a live status line of what is running." """

    def test_shows_what_is_running(self, project):
        """ "Zest shows a live status line of what is running."  An unnamed dependency's output isn't
        shown, so its name can appear only in the status line (or another progress display)."""
        # ASSUMPTION: the status line is drawn on a terminal and names each running task, so a
        # task that is running for a while shows up by name in the terminal output even though its
        # own output isn't printed.
        zestfile(
            project,
            """
            from zest import needs

            def slowprep():
                record("slowprep")
                time.sleep(1.5)
                print("SLOWPREP-NOISE")

            def top(p=needs(slowprep)):
                record("top")
        """,
        )
        r = project.zest_tty("top", "-j", "2")
        assert r.ok, r
        assert project.count("slowprep") == 1 and project.count("top") == 1
        assert "slowprep" in r.out, r
        assert "SLOWPREP-NOISE" not in r.out, r


class TestInteractiveTerminal:
    """ "An interactive run has the terminal to itself." """

    def test_nothing_else_prints_while_it_runs(self, project):
        """ "An interactive run has the terminal to itself.\""""
        zestfile(
            project,
            """
            from zest import interactive, needs, sh

            def prep():
                record("prep")

            @interactive
            def ui(p=needs(prep)):
                record("ui")
                print("UI-START", flush=True)
                sh("fake-tool tty")
                time.sleep(0.6)
                print("UI-END", flush=True)

            def noisy():
                for i in range(12):
                    print(f"noisy-{i}", flush=True)
                    time.sleep(0.1)
        """,
        )
        r = project.zest_tty("ui", "noisy", "-j", "2")
        assert r.ok, r
        start, end = r.out.index("UI-START"), r.out.index("UI-END")
        assert "noisy-" not in r.out[start:end], r
        assert project.events("prep")[0]["time"] <= project.events("ui")[0]["time"]
        assert "noisy-11" in r.out

    def test_the_task_gets_a_real_terminal(self, project):
        """ "An interactive run has the terminal to itself.\""""
        zestfile(
            project,
            """
            from zest import interactive, sh

            @interactive
            def ui():
                sh("fake-tool tty")
        """,
        )
        r = project.zest_tty("ui")
        assert r.ok, r
        assert "stdin=tty" in r.out
        assert "stdout=tty" in r.out


class TestTasksThatDontFit:
    """ "A task that asks for more CPUs than an executor has runs on its own there, using all of
    them. If a task needs more of any other resource, including a pool, than any executor in use can
    give it, Zest reports an error before anything runs, naming the task and the resource. `--force`
    runs such a task anyway, on its own, ignoring the limits it exceeds." """

    def test_more_cpus_than_the_budget_runs_on_its_own(self, project):
        """ "A task that asks for more CPUs than an executor has runs on its own there\""""
        zestfile(
            project,
            """
            from zest import each, needs, uses

            @uses(cpus=8)
            def big():
                _work("big")

            def small(i: int = each(range(3))):
                _work(f"small{i}")

            def everything(b=needs(big), s=needs(small)):
                record("everything")
        """,
        )
        r = project.zest("everything", "-j", "4")
        assert r.ok, r
        assert project.count("everything") == 1
        big = [e for e in project.events("active") if e["label"] == "big"]
        assert len(big) == 1
        assert big[0]["n"] == 1

    def test_a_resource_no_executor_can_give_is_an_error_before_anything_runs(self, project):
        """ "If a task needs more of any other resource ... than any executor in use can give it, Zest
        reports an error before anything runs, naming the task and the resource\""""
        zestfile(
            project,
            """
            from zest import needs, uses

            @uses(gpu=1)
            def train():
                record("train")

            def other():
                record("other")

            def both(t=needs(train), o=needs(other)):
                record("both")
        """,
        )
        project.write("zest.local.toml", "[tool.zest]\nlocal-resources = { gpu = 0 }\n")
        assert project.zest("other").ok
        project.clear_events()
        r = project.zest("both")
        assert not r.ok
        assert "train" in r.output and "gpu" in r.output, r
        assert project.count("train") == 0
        assert project.count("other") == 0
        assert project.count("both") == 0

    def test_more_of_a_pool_than_its_limit_is_an_error(self, project):
        """ "If a task needs more of any other resource, including a pool, than any executor in use
        can give it, Zest reports an error\""""
        zestfile(
            project,
            """
            from zest import pools, uses

            pools(licence_a=4)

            @uses(licence_a=5)
            def greedy():
                record("greedy")

            @uses(licence_a=4)
            def modest():
                record("modest")
        """,
        )
        assert project.zest("modest").ok
        r = project.zest("greedy")
        assert not r.ok
        assert "greedy" in r.output and "licence_a" in r.output, r
        assert project.count("greedy") == 0

    def test_force_runs_it_anyway(self, project):
        """ "`--force` runs such a task anyway\""""
        zestfile(
            project,
            """
            from zest import uses

            @uses(gpu=1)
            def train():
                record("train")
        """,
        )
        project.write("zest.local.toml", "[tool.zest]\nlocal-resources = { gpu = 0 }\n")
        assert not project.zest("train").ok
        r = project.zest("train", "--force")
        assert r.ok, r
        assert project.count("train") == 1

    def test_force_runs_it_on_its_own(self, project):
        """ "`--force` runs such a task anyway, on its own, ignoring the limits it exceeds\""""
        zestfile(
            project,
            """
            from zest import each, needs, pools, uses

            pools(licence_a=4)

            @uses(licence_a=5)
            def greedy():
                _work("greedy")

            @uses(licence_a=1)
            def small(i: int = each(range(3))):
                _work(f"small{i}")

            def everything(g=needs(greedy), s=needs(small)):
                record("everything")
        """,
        )
        r = project.zest("everything", "--force", "-j", "8")
        assert r.ok, r
        assert project.count("everything") == 1
        greedy = [e for e in project.events("active") if e["label"] == "greedy"]
        assert len(greedy) == 1
        assert greedy[0]["n"] == 1
