"""docs/Zestfiles.md, "## Running tests with pytest": the pytest plugin that collects Zestfile.py files.

ASSUMPTION: the plugin registers itself through a pytest entry point when Zest is installed, so
`pytest` needs no `-p` option. The harness's environment (cache, event log, stand-in tools on PATH)
is inherited by the `pytester` runs.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import re
import textwrap
import time
import xml.etree.ElementTree as ET
from pathlib import Path


def zestfile(pytester, source: str, dir: str = ".") -> Path:
    path = pytester.path / dir / "Zestfile.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))
    return path


SIM = """
    from types import SimpleNamespace
    from zest import needs, each, test, Out, TaskFailed
    from zest_testing import record

    def sim(seed: int = 1, *, out: Out):
        record("sim", seed=seed)
        (out / "sim.log").write_text(f"seed {seed}")
        return SimpleNamespace(passed=True, summary=f"seed {seed} did not pass")

    @test
    def sim_passes(seed: int = each(range(3)), result=needs(sim)):
        \"\"\"One test per seed.\"\"\"
        record("sim_passes", seed=seed)
        if not result.passed:
            raise TaskFailed(result.summary)

    @test
    def regression(runs=needs(sim, seed=each(range(3)))):
        \"\"\"One test covering every seed.\"\"\"
        record("regression", seeds=sorted(key.seed for key in runs))
"""


def line_with(result, text: str) -> str:
    for line in result.stdout.lines:
        if text in line:
            return line
    raise AssertionError(f"no output line contains {text!r}:\n{result.stdout.str()}")


class TestCollection:
    """ "Installing Zest also installs a pytest plugin that collects `Zestfile.py` files, so running
    `pytest` in a directory runs the tests of every Zestfile below it." """

    def test_tests_of_every_zestfile_below_the_directory_run(self, pytester, project):
        """ "running `pytest` in a directory runs the tests of every Zestfile below it\""""
        zestfile(
            pytester,
            """
            from zest import test
            from zest_testing import record

            @test
            def top_test():
                record("top_test")
        """,
        )
        zestfile(
            pytester,
            """
            from zest import test
            from zest_testing import record

            @test
            def sub_test():
                record("sub_test")
        """,
            dir="sub",
        )
        zestfile(
            pytester,
            """
            from zest import test
            from zest_testing import record

            @test
            def deep_test():
                record("deep_test")
        """,
            dir="sub/deeper",
        )
        result = pytester.runpytest_subprocess("-v")
        result.assert_outcomes(passed=3)
        result.stdout.fnmatch_lines(
            [
                "*Zestfile.py::top_test*PASSED*",
                "*sub/Zestfile.py::sub_test*PASSED*",
                "*sub/deeper/Zestfile.py::deep_test*PASSED*",
            ]
        )
        assert [project.count(n) for n in ("top_test", "sub_test", "deep_test")] == [1, 1, 1]

    def test_only_tests_are_collected(self, pytester, project):
        """ "runs the tests of every Zestfile below it" - a task that isn't a `@test` isn't one."""
        # ASSUMPTION: plain tasks are not collected as pytest tests.
        zestfile(
            pytester,
            """
            from zest import test
            from zest_testing import record

            def chore():
                record("chore")

            @test
            def check():
                record("check")
        """,
        )
        result = pytester.runpytest_subprocess("-v")
        result.assert_outcomes(passed=1)
        assert project.count("check") == 1
        assert project.count("chore") == 0


class TestParameterisedTests:
    """ "**Parameterised tests:** a test that sweeps one of its own parameters appears as one pytest
    test per point, like `pytest.mark.parametrize`. In the example, `sim_passes` appears as
    `Zestfile.py::sim_passes[seed=3]` and so on. A test that depends on a fan-out, like
    `regression`, is a single test." """

    def test_one_pytest_test_per_point(self, pytester):
        """ "`sim_passes` appears as `Zestfile.py::sim_passes[seed=3]` and so on\""""
        zestfile(pytester, SIM)
        result = pytester.runpytest_subprocess("--collect-only", "-q")
        ids = [line.strip() for line in result.stdout.lines if "::" in line]
        for seed in range(3):
            assert f"Zestfile.py::sim_passes[seed={seed}]" in ids

    def test_fan_out_dependant_is_a_single_test(self, pytester):
        """ "A test that depends on a fan-out, like `regression`, is a single test.\""""
        zestfile(pytester, SIM)
        result = pytester.runpytest_subprocess("--collect-only", "-q")
        ids = [line.strip() for line in result.stdout.lines if "::" in line]
        assert ids.count("Zestfile.py::regression") == 1
        assert not [i for i in ids if i.startswith("Zestfile.py::regression[")]
        assert len(ids) == 4

    def test_running_all_points_and_the_fan_out_test(self, pytester, project):
        """ "In the example, `sim_passes` and `regression` share the same 100 `sim` runs" - as tests."""
        zestfile(pytester, SIM)
        result = pytester.runpytest_subprocess("-v")
        result.assert_outcomes(passed=4)
        assert sorted(e["seed"] for e in project.events("sim_passes")) == [0, 1, 2]
        assert sorted(e["seed"] for e in project.events("sim")) == [0, 1, 2]

    def test_one_point_by_test_id(self, pytester, project):
        """ "`-k` and test IDs work as usual.\""""
        zestfile(pytester, SIM)
        result = pytester.runpytest_subprocess("Zestfile.py::sim_passes[seed=2]")
        result.assert_outcomes(passed=1)
        assert [e["seed"] for e in project.events("sim_passes")] == [2]
        assert project.count("regression") == 0


class TestMarks:
    """ "**Marks:** pytest marks work directly on test tasks, e.g. `@pytest.mark.nightly` and then
    `pytest -m nightly`. `-k` and test IDs work as usual." """

    SOURCE = """
        import pytest
        from zest import test
        from zest_testing import record

        @pytest.mark.nightly
        @test
        def slow_check():
            record("slow_check")

        @test
        def quick_check():
            record("quick_check")
    """

    def _setup(self, pytester):
        pytester.makeini("[pytest]\nmarkers =\n    nightly: runs nightly\n")
        zestfile(pytester, self.SOURCE)

    def test_m_selects_marked_tests(self, pytester, project):
        """ "`@pytest.mark.nightly` and then `pytest -m nightly`\""""
        self._setup(pytester)
        result = pytester.runpytest_subprocess("-m", "nightly")
        result.assert_outcomes(passed=1)
        assert project.count("slow_check") == 1
        assert project.count("quick_check") == 0

    def test_m_not_deselects_marked_tests(self, pytester, project):
        """ "pytest marks work directly on test tasks\""""
        self._setup(pytester)
        result = pytester.runpytest_subprocess("-m", "not nightly")
        result.assert_outcomes(passed=1)
        assert project.count("slow_check") == 0
        assert project.count("quick_check") == 1

    def test_k_selects_by_name(self, pytester, project):
        """ "`-k` and test IDs work as usual.\""""
        self._setup(pytester)
        result = pytester.runpytest_subprocess("-k", "quick")
        result.assert_outcomes(passed=1)
        assert project.count("quick_check") == 1
        assert project.count("slow_check") == 0

    def test_test_id_selects_one_test(self, pytester, project):
        """ "`-k` and test IDs work as usual.\""""
        self._setup(pytester)
        result = pytester.runpytest_subprocess("Zestfile.py::slow_check")
        result.assert_outcomes(passed=1)
        assert project.count("slow_check") == 1
        assert project.count("quick_check") == 0


class TestOutcomes:
    """ "**Outcomes:** a test that raises is reported as *failed*. A test whose dependency failed is
    reported as an *error*, naming the dependency, and that dependency's failure is reported only
    once. Failure reports include the end of the log, the chain of tasks and a command that reruns
    just the failing task." """

    def test_a_test_that_raises_is_failed(self, pytester):
        """ "a test that raises is reported as *failed*\""""
        zestfile(
            pytester,
            """
            from zest import test, TaskFailed

            @test
            def broken():
                raise TaskFailed("the check did not pass")
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(failed=1)

    def test_a_test_whose_dependency_failed_is_an_error(self, pytester, project):
        """ "A test whose dependency failed is reported as an *error*, naming the dependency\""""
        zestfile(
            pytester,
            """
            from zest import test, needs, TaskFailed
            from zest_testing import record

            def base_setup():
                raise TaskFailed("base exploded")

            @test
            def uses_base(b=needs(base_setup)):
                record("uses_base")
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(errors=1)
        assert "base_setup" in result.stdout.str()
        assert project.count("uses_base") == 0

    def test_dependency_failure_is_reported_once(self, pytester):
        """ "that dependency's failure is reported only once\""""
        # ASSUMPTION: with two tests that depend on one failing task, its message appears exactly
        # once in the whole output.
        zestfile(
            pytester,
            """
            from zest import test, needs, TaskFailed

            def base_setup():
                raise TaskFailed("base exploded")

            @test
            def first(b=needs(base_setup)):
                pass

            @test
            def second(b=needs(base_setup)):
                pass
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(errors=2)
        assert result.stdout.str().count("base exploded") == 1

    def test_failure_report_has_end_of_log_and_rerun_command(self, pytester):
        """ "Failure reports include the end of the log ... and a command that reruns just the failing task.\""""
        zestfile(
            pytester,
            """
            from zest import test, TaskFailed

            @test
            def noisy_failure():
                for i in range(60):
                    print(f"log-line-{i}")
                raise TaskFailed("nope")
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(failed=1)
        text = result.stdout.str()
        assert "log-line-59" in text
        assert re.search(r"zest\s+noisy_failure\b", text)

    def test_error_report_has_chain_and_rerun_command_for_the_dependency(self, pytester):
        """ "Failure reports include ... the chain of tasks and a command that reruns just the failing task.\""""
        zestfile(
            pytester,
            """
            from zest import test, needs, TaskFailed

            def leaf_task():
                for i in range(60):
                    print(f"leaf-line-{i}")
                raise TaskFailed("leaf broke")

            @test
            def top_test(x=needs(leaf_task)):
                pass
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(errors=1)
        text = result.stdout.str()
        assert re.search(r"top_test\s*(→|->)\s*leaf_task", text)
        assert re.search(r"zest\s+leaf_task\b", text)
        assert "leaf-line-59" in text


class TestCachedPasses:
    """ "**Cached passes** are reported as passed and marked as cached in pytest's verbose output.
    `pytest --zest-rerun` ignores the cache." """

    SOURCE = """
        from zest import test
        from zest_testing import record

        @test
        def stable():
            record("stable")
    """

    def test_cached_pass_is_passed_and_marked_cached(self, pytester, project):
        """ "Cached passes are reported as passed and marked as cached in pytest's verbose output.\""""
        zestfile(pytester, self.SOURCE)
        first = pytester.runpytest_subprocess("-v")
        first.assert_outcomes(passed=1)
        assert "cached" not in line_with(first, "Zestfile.py::stable").lower()

        second = pytester.runpytest_subprocess("-v")
        second.assert_outcomes(passed=1)
        assert "cached" in line_with(second, "Zestfile.py::stable").lower()
        assert project.count("stable") == 1

    def test_zest_rerun_ignores_the_cache(self, pytester, project):
        """ "`pytest --zest-rerun` ignores the cache.\""""
        zestfile(pytester, self.SOURCE)
        pytester.runpytest_subprocess().assert_outcomes(passed=1)
        again = pytester.runpytest_subprocess("--zest-rerun", "-v")
        again.assert_outcomes(passed=1)
        assert project.count("stable") == 2
        assert "cached" not in line_with(again, "Zestfile.py::stable").lower()


class TestScheduling:
    """ "**Scheduling:** Zest runs the selected tests with its own scheduling, parallelism and
    executors, and pytest reports each test as it finishes." """

    def test_independent_tests_run_in_parallel(self, pytester):
        """ "Zest runs the selected tests with its own scheduling, parallelism and executors\""""
        # ASSUMPTION: with no options, Zest's default CPU budget allows two one-CPU tests at once.
        zestfile(
            pytester,
            """
            from zest import test
            from zest_testing import barrier

            @test
            def left():
                barrier("pair", 2)

            @test
            def right():
                barrier("pair", 2)
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(passed=2)

    def test_tests_use_zests_executors(self, pytester, project):
        """ "Zest runs the selected tests with its own scheduling, parallelism and executors\""""
        zestfile(
            pytester,
            """
            from zest import test, executor, runs_on
            from zest_testing import record

            executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}")

            @test
            @runs_on("farm")
            def far():
                record("far")

            @test
            def near():
                record("near")
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(passed=2)
        assert project.count("far") == 1 and project.count("near") == 1
        assert project.count("fake-farm.submit") == 1

    def test_tests_use_zests_cpu_budget(self, pytester, project):
        """ "Zest runs the selected tests with its own scheduling, parallelism and executors\" - the
        `cpus` setting limits how many run at once."""
        pytester.makepyprojecttoml("[tool.zest]\ncpus = 1\n")
        zestfile(
            pytester,
            """
            import os, time
            from pathlib import Path
            from zest import test
            from zest_testing import record

            def _busy(label):
                d = Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "busy"
                d.mkdir(exist_ok=True)
                (d / label).touch()
                n = len(list(d.iterdir()))
                time.sleep(0.3)
                (d / label).unlink()
                record("busy", n=n)

            @test
            def one():
                _busy("one")

            @test
            def two():
                _busy("two")
        """,
        )
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(passed=2)
        assert [e["n"] for e in project.events("busy")] == [1, 1]

    def test_each_test_is_reported_as_it_finishes(self, pytester, monkeypatch, tmp_path):
        """ "pytest reports each test as it finishes.\""""
        release = tmp_path / "release-slow"
        zestfile(
            pytester,
            f"""
            from pathlib import Path
            from zest import test
            from zest_testing import wait_for_file

            @test
            def fast_one():
                pass

            @test
            def slow_one():
                wait_for_file({str(release)!r})
        """,
        )
        monkeypatch.setenv("PYTHONUNBUFFERED", "1")
        import subprocess
        import sys

        proc = pytester.popen(
            [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            seen = ""
            deadline = time.monotonic() + 30
            while "fast_one PASSED" not in seen and time.monotonic() < deadline:
                line = proc.stdout.readline()
                if not line:
                    break
                seen += line.decode()
            assert "fast_one PASSED" in seen, seen
            assert proc.poll() is None, "pytest finished before the slow test was released"
            release.write_text("go")
            rest, _ = proc.communicate(timeout=60)
            assert "slow_one PASSED" in seen + rest.decode()
        finally:
            if proc.poll() is None:
                proc.kill()


class TestNoDuplicates:
    """ "**No duplicates:** a test is collected only from the Zestfile that defines it, so tests that
    another Zestfile includes aren't collected twice." """

    def _setup(self, pytester):
        zestfile(
            pytester,
            """
            from zest import test, include
            from zest_testing import record

            lib = include("lib")

            @test
            def own_test():
                record("own_test")
        """,
        )
        zestfile(
            pytester,
            """
            from zest import test
            from zest_testing import record

            @test
            def lib_test():
                record("lib_test")
        """,
            dir="lib",
        )

    def test_included_test_is_collected_once(self, pytester):
        """ "a test is collected only from the Zestfile that defines it\""""
        self._setup(pytester)
        result = pytester.runpytest_subprocess("--collect-only", "-q")
        ids = [line.strip() for line in result.stdout.lines if "::" in line]
        assert sorted(ids) == ["Zestfile.py::own_test", "lib/Zestfile.py::lib_test"]

    def test_included_test_runs_once(self, pytester, project):
        """ "tests that another Zestfile includes aren't collected twice\""""
        self._setup(pytester)
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(passed=2)
        assert project.count("lib_test") == 1


class TestJUnitXml:
    """ "Editors and CI systems that understand pytest therefore show Zest tests like any other tests,
    for example in an editor's test view or in JUnit XML reports." """

    def test_junit_xml_lists_every_test(self, pytester):
        """ "Zest tests like any other tests, for example ... in JUnit XML reports.\""""
        zestfile(pytester, SIM.replace("passed=True", "passed=seed != 1"))
        result = pytester.runpytest_subprocess("--junitxml=report.xml")
        result.assert_outcomes(passed=3, failed=1)
        root = ET.parse(pytester.path / "report.xml").getroot()
        cases = {c.get("name"): c for c in root.iter("testcase")}
        assert {"sim_passes[seed=0]", "sim_passes[seed=1]", "sim_passes[seed=2]", "regression"} <= set(cases)
        assert cases["sim_passes[seed=1]"].find("failure") is not None
        assert cases["sim_passes[seed=0]"].find("failure") is None
        assert cases["regression"].find("failure") is None
