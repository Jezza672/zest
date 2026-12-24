"""The pytest plugin's items, marks and outcomes, checked through pytester (wiki Architecture §8, pytest plugin)."""

import os
import re
import subprocess
import sys
import textwrap

import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user's cache and home out of the pytest runs."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))


def zestfile(pytester, source: str, directory: str = ".") -> None:
    path = pytester.path / directory / "Zestfile.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))


def ids(result) -> list[str]:
    return [line.strip() for line in result.stdout.lines if "::" in line]


SWEEP = """
    from zest import test, each

    @test
    def sim_passes(seed: int = each(range(3)), width: int = 8):
        pass
"""


def test_the_id_of_a_swept_test_has_the_swept_values_and_not_the_other_parameters(pytester):
    zestfile(pytester, SWEEP)
    result = pytester.runpytest_subprocess("--collect-only", "-q")
    assert ids(result) == [f"Zestfile.py::sim_passes[seed={seed}]" for seed in range(3)]


def test_ids_are_relative_to_the_root_directory(pytester):
    zestfile(pytester, SWEEP, "sub/deeper")
    result = pytester.runpytest_subprocess("--collect-only", "-q")
    assert ids(result)[0] == "sub/deeper/Zestfile.py::sim_passes[seed=0]"


def test_a_test_id_selects_one_point(pytester):
    zestfile(pytester, SWEEP)
    result = pytester.runpytest_subprocess("-v", "Zestfile.py::sim_passes[seed=1]")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*Zestfile.py::sim_passes[[]seed=1]*PASSED*"])


def test_k_selects_by_the_name_of_the_test(pytester):
    zestfile(pytester, SWEEP + "\n    @test\n    def other():\n        pass\n")
    result = pytester.runpytest_subprocess("-k", "other")
    result.assert_outcomes(passed=1)
    result = pytester.runpytest_subprocess("-k", "sim_passes")
    result.assert_outcomes(passed=3)


MARKED = """
    import pytest
    from zest import test, mark

    @mark.nightly
    @test
    def zest_marked():
        pass

    @pytest.mark.nightly
    @test
    def pytest_marked_above():
        pass

    @test
    @pytest.mark.nightly
    def pytest_marked_below():
        pass

    @mark.timeout(60)
    @test
    def with_arguments():
        pass

    @test
    def unmarked():
        pass
"""


@pytest.fixture
def marked(pytester):
    pytester.makeini("[pytest]\nmarkers =\n    nightly: runs nightly\n")
    zestfile(pytester, MARKED)


def test_a_zest_mark_and_a_pytest_mark_select_with_m(pytester, marked):
    result = pytester.runpytest_subprocess("-m", "nightly", "--collect-only", "-q")
    assert ids(result) == [
        "Zestfile.py::zest_marked",
        "Zestfile.py::pytest_marked_above",
        "Zestfile.py::pytest_marked_below",
    ]


def test_m_not_leaves_the_unmarked_tests(pytester, marked):
    result = pytester.runpytest_subprocess("-m", "not nightly", "--collect-only", "-q")
    assert ids(result) == ["Zestfile.py::with_arguments", "Zestfile.py::unmarked"]


def test_a_mark_with_arguments_reaches_the_item(pytester, marked):
    pytester.makeconftest(
        """
        def pytest_collection_modifyitems(items):
            for item in items:
                mark = item.get_closest_marker("timeout")
                if mark is not None:
                    print("MARK", item.name, mark.args)
        """
    )
    result = pytester.runpytest_subprocess("--collect-only", "-s")
    result.stdout.fnmatch_lines(["MARK with_arguments (60,)"])


def test_a_failed_test_has_the_failure_the_rerun_command_and_the_end_of_the_log(pytester):
    zestfile(
        pytester,
        """
        from zest import test, TaskFailed

        @test
        def broken():
            print("log line")
            raise TaskFailed("the check did not pass")
        """,
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            "*broken failed: the check did not pass",
            "*rerun with: zest broken",
            "*end of the log of broken:",
            "*log line",
        ]
    )


def test_an_error_names_the_dependency_and_the_failure_is_in_the_report_of_the_first_test_only(pytester):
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
    text = result.stdout.str()
    assert text.count("base exploded") == 1
    assert text.count("dependency `base_setup` failed") >= 2
    result.stdout.fnmatch_lines(["*first -> base_setup failed: base exploded", "*second -> base_setup failed; *"])


def test_the_verbose_line_of_a_cached_test_says_cached(pytester):
    zestfile(pytester, "from zest import test\n\n@test\ndef stable():\n    pass\n")
    pytester.runpytest_subprocess().assert_outcomes(passed=1)
    result = pytester.runpytest_subprocess("-v")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*Zestfile.py::stable PASSED (cached)*"])


def test_every_finished_test_has_a_line_of_its_own_in_verbose_output(pytester):
    zestfile(pytester, SWEEP)
    result = pytester.runpytest_subprocess("-v")
    lines = [line for line in result.stdout.lines if "Zestfile.py::" in line]
    pattern = r"Zestfile\.py::sim_passes\[seed=\d\] PASSED +\[ *\d+%\]"
    assert len(lines) == 3 and all(re.fullmatch(pattern, line) for line in lines), lines


def test_x_stops_the_run_at_the_first_failure(pytester):
    zestfile(
        pytester,
        """
        from zest import test, TaskFailed

        @test
        def a_bad():
            raise TaskFailed("bad")

        @test
        def b_bad():
            raise TaskFailed("also bad")
        """,
    )
    result = pytester.runpytest_subprocess("-x")
    result.assert_outcomes(failed=1)


def test_maxfail_counts_failed_tests(pytester):
    zestfile(
        pytester,
        """
        from zest import test, TaskFailed, each

        @test
        def bad(n: int = each(range(4))):
            raise TaskFailed("bad")
        """,
    )
    result = pytester.runpytest_subprocess("--maxfail=2")
    outcomes = result.parseoutcomes()
    assert 2 <= outcomes["failed"] < 4


def test_failures_dont_stop_the_other_tests_by_default(pytester):
    pytester.makepyprojecttoml("[tool.zest]\ncpus = 1\n")  # one test at a time, the failing one first
    zestfile(
        pytester,
        """
        from zest import test, TaskFailed

        @test
        def a_bad():
            raise TaskFailed("bad")

        @test
        def b_good():
            pass

        @test
        def c_good():
            pass
        """,
    )
    pytester.runpytest_subprocess().assert_outcomes(passed=2, failed=1)


def test_ordinary_tests_run_with_zest_tests(pytester):
    pytester.makepyfile(test_plain="def test_plain():\n    pass\n")
    zestfile(pytester, "from zest import test\n\n@test\ndef zesty():\n    pass\n")
    result = pytester.runpytest_subprocess("-v")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["*test_plain.py::test_plain PASSED*", "*Zestfile.py::zesty PASSED*"])


def test_a_zestfile_that_cant_be_loaded_is_a_collection_error(pytester):
    zestfile(pytester, "raise RuntimeError('broken top level')\n")
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=1)
    assert "broken top level" in result.stdout.str()


def test_roots_run_one_after_another_each_with_its_own_cache(pytester):
    for name in ("one", "two"):
        (pytester.path / name).mkdir()
        (pytester.path / name / "pyproject.toml").write_text("")
        zestfile(pytester, f"from zest import test\n\n@test\ndef {name}_test():\n    pass\n", name)
    result = pytester.runpytest_subprocess("-v")
    result.assert_outcomes(passed=2)
    assert (pytester.path / "one" / ".zest").is_dir() and (pytester.path / "two" / ".zest").is_dir()


def run_python(code: str, cwd) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPROFILEIMPORTTIME": "1"}
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False, env=env, cwd=cwd)


ALLOWED_AT_LOAD = {
    "zest",
    "zest._version",
    "zest.core",
    "zest.core.encoding",
    "zest.core.errors",
    "zest.core.ir",
    "zest.core.locations",
    "zest.core.resources",
    "zest.core.times",
    "zest.frontend",
    "zest.frontend.declarations",
    "zest.frontend.globbing",
    "zest.frontend.locate",
    "zest.frontend.ownership",
    "zest.surfaces",
    "zest.surfaces.pytest_plugin",
    "zest.surfaces.reports",
}


def zest_modules(profile: str) -> set[str]:
    return {name for line in profile.splitlines() if (name := line.split("|")[-1].strip()).split(".")[0] == "zest"}


def test_loading_the_plugin_imports_only_the_allowed_zest_modules(tmp_path):
    done = run_python("import zest.surfaces.pytest_plugin", tmp_path)
    assert done.returncode == 0, done.stderr
    assert zest_modules(done.stderr) - ALLOWED_AT_LOAD == set()


def test_a_pytest_run_without_a_zestfile_loads_none_of_the_session_executor_or_state_layers(pytester, monkeypatch):
    monkeypatch.setenv("PYTHONPROFILEIMPORTTIME", "1")
    pytester.makepyfile(test_plain="def test_plain():\n    pass\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=1)
    imported = [line.split("|")[-1].strip() for line in result.stderr.lines if "|" in line]
    assert "zest.core.ir" in imported  # the plugin loaded, and its own imports are logged
    assert zest_modules(result.stderr.str()) - ALLOWED_AT_LOAD == set()


FAILING_DEPENDENCIES = """
    from zest import test, needs, TaskFailed

    def d1():
        raise TaskFailed("d1 exploded")

    def d2():
        raise TaskFailed("d2 exploded")

    @test
    def t(a=needs(d1), b=needs(d2)):
        pass
"""


def test_zestfile_named_on_the_command_line_is_collected_as_zest_tests_only(pytester):
    zestfile(
        pytester,
        """
        from zest import test

        @test
        def test_a():
            pass

        def test_not_a_zest_test():
            raise RuntimeError("an ordinary function in a Zestfile isn't a test")
        """,
    )
    for args in (["Zestfile.py"], ["Zestfile.py::test_a"], ["-o", "python_files=*.py"]):
        result = pytester.runpytest_subprocess("--collect-only", "-q", *args)
        assert ids(result) == ["Zestfile.py::test_a"], args
    pytester.runpytest_subprocess("Zestfile.py").assert_outcomes(passed=1)


def test_a_verbose_run_from_a_subdirectory_below_the_root_directory_reports_each_test(pytester):
    pytester.makeini("[pytest]\n")
    zestfile(pytester, "from zest import test\n\n@test\ndef t():\n    pass\n", "sub")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider"],
        cwd=pytester.path / "sub",
        capture_output=True,
        text=True,
        check=False,
    )
    assert "INTERNALERROR" not in result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "Zestfile.py::t PASSED" in result.stdout


def test_a_test_with_two_failing_dependencies_is_one_error_that_names_both_once(pytester):
    zestfile(pytester, FAILING_DEPENDENCIES)
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=1)
    text = result.stdout.str()
    assert text.count("d1 exploded") == 1 and text.count("d2 exploded") == 1
    assert "t -> d1 failed" in text and "t -> d2 failed" in text


def test_collecting_only_runs_no_task_and_no_dependency(pytester):
    marker = pytester.path / "ran.txt"
    zestfile(
        pytester,
        f"""
        from zest import test, needs, each

        def dep():
            open({str(marker)!r}, "a").write("dep ")

        @test
        def t(n: int = each(range(2)), d=needs(dep)):
            open({str(marker)!r}, "a").write("test ")
        """,
    )
    result = pytester.runpytest_subprocess("--collect-only", "-q")
    assert ids(result) == ["Zestfile.py::t[n=0]", "Zestfile.py::t[n=1]"]
    assert not marker.exists()


def test_a_failing_source_that_two_tests_sweep_is_shown_in_full_once_with_the_rerun_command(pytester):
    pytester.makepyprojecttoml("")
    zestfile(
        pytester,
        """
        from zest import test, each, source, TaskFailed

        @source
        def seeds():
            raise TaskFailed("source boom")

        @test
        def one(seed: int = each(seeds)):
            pass

        @test
        def two(seed: int = each(seeds)):
            pass
        """,
        "sub",
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=2)
    text = result.stdout.str()
    assert text.count("source boom") == 1
    assert "one -> seeds failed" in text and "two -> seeds failed; the full report is with" in text
    assert text.count("rerun with: zest sub:seeds") == 1


def test_a_failing_dependency_of_a_test_in_a_subdirectory_has_a_rerun_command_that_names_it_and_its_value(pytester):
    pytester.makepyprojecttoml("")
    zestfile(
        pytester,
        """
        from zest import test, needs, TaskFailed

        def leaf(seed: int = 1):
            raise TaskFailed("leaf broke")

        @test
        def t(r=needs(leaf, seed=3)):
            pass
        """,
        "sub",
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*rerun with: zest sub:leaf seed=3"])


def test_a_chain_of_three_tasks_names_every_task(pytester):
    zestfile(
        pytester,
        """
        from zest import test, needs, TaskFailed

        def leaf():
            raise TaskFailed("leaf broke")

        def mid(x=needs(leaf)):
            pass

        @test
        def top(y=needs(mid)):
            pass
        """,
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*top -> mid -> leaf failed: leaf broke"])


def test_the_end_of_both_streams_of_a_long_log_is_shown_and_the_start_isnt(pytester):
    zestfile(
        pytester,
        """
        import sys
        import time
        from zest import test, TaskFailed

        @test
        def noisy():
            for i in range(3000):
                print(f"out-{i}", flush=True)
                print(f"err-{i}", file=sys.stderr, flush=True)
            time.sleep(0.3)  # the two streams reach the log separately, so let the bulk of both settle first
            print("out-end", flush=True)
            time.sleep(0.1)
            print("err-end", file=sys.stderr, flush=True)
            raise TaskFailed("done")
        """,
    )
    text = pytester.runpytest_subprocess().stdout.str()
    assert "out-end" in text and "err-end" in text
    assert "out-0\n" not in text and "err-0\n" not in text


def test_a_test_that_takes_time_has_that_time_in_the_junit_report(pytester):
    zestfile(pytester, "import time\nfrom zest import test\n\n@test\ndef slow():\n    time.sleep(0.2)\n")
    pytester.runpytest_subprocess("--junit-xml=report.xml").assert_outcomes(passed=1)
    import xml.etree.ElementTree as ET

    case = ET.parse(pytester.path / "report.xml").getroot().find(".//testcase")
    assert case is not None and float(case.get("time", "0")) >= 0.2


def test_the_arguments_of_a_mark_reach_the_item(pytester):
    zestfile(
        pytester,
        """
        from zest import test, mark

        @mark.timeout(60, method="signal")
        @test
        def t():
            pass
        """,
    )
    pytester.makeconftest(
        """
        def pytest_collection_modifyitems(items):
            for item in items:
                mark = item.get_closest_marker("timeout")
                print("MARK", mark.args, mark.kwargs)
        """
    )
    result = pytester.runpytest_subprocess("--collect-only", "-s")
    result.stdout.fnmatch_lines(["MARK (60,) {'method': 'signal'}"])


def test_a_skip_mark_leaves_the_test_out_without_running_it(pytester):
    marker = pytester.path / "ran.txt"
    zestfile(
        pytester,
        f"""
        import sys
        from zest import test, mark

        def ran(name):
            open({str(marker)!r}, "a").write(name + " ")

        @mark.skip(reason="not on this machine")
        @test
        def skipped():
            ran("skipped")

        @mark.skipif(sys.platform != "nowhere", reason="wrong platform")
        @test
        def skipped_if():
            ran("skipped_if")

        @mark.skipif("sys.platform == 'nowhere'", reason="never")
        @test
        def kept():
            ran("kept")

        @mark.skipif(False, reason="not skipped")
        @test
        def kept_too():
            ran("kept_too")
        """,
    )
    result = pytester.runpytest_subprocess("-rs")
    result.assert_outcomes(passed=2, skipped=2)
    result.stdout.fnmatch_lines(["*SKIPPED*not on this machine*", "*SKIPPED*wrong platform*"])
    assert sorted(marker.read_text().split()) == ["kept", "kept_too"]


def test_an_xfail_mark_is_a_collection_error_that_says_it_isnt_supported(pytester):
    zestfile(
        pytester,
        """
        import pytest
        from zest import test

        @pytest.mark.xfail
        @test
        def t():
            pass
        """,
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=1)
    assert "marked xfail, which Zest tests don't support" in result.stdout.str()


def test_a_zest_warning_is_in_pytests_warnings_summary(pytester):
    zestfile(
        pytester,
        """
        from zest import test
        from zest.exec import capture

        @test
        def t():
            capture.warn("a task warning")
        """,
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*warnings summary*", "*a task warning*"])


def test_a_warning_filter_that_makes_warnings_errors_doesnt_break_the_run(pytester):
    zestfile(
        pytester,
        """
        from zest import test
        from zest.exec import capture

        @test
        def t():
            capture.warn("a task warning")
        """,
    )
    result = pytester.runpytest_subprocess("-W", "error")
    result.assert_outcomes(passed=1, warnings=1)
    assert "INTERNALERROR" not in result.stdout.str() + result.stderr.str()


def test_a_decorated_zest_helper_isnt_shadowed_by_the_helper_of_another_directory_an_ordinary_test_imports(pytester):
    (pytester.path / "helpers.py").write_text('WHO = "ordinary"\n')
    pytester.makepyfile(test_plain='import helpers\n\ndef test_plain():\n    assert helpers.WHO == "ordinary"\n')
    (pytester.path / "sub").mkdir()
    (pytester.path / "sub" / "helpers.py").write_text('WHO = "zestfile"\n')
    zestfile(
        pytester,
        """
        import helpers
        from zest import test, each

        @test
        def t(who=each([helpers.WHO])):
            assert who == "zestfile"
        """,
        "sub",
    )
    pytester.runpytest_subprocess("-v").assert_outcomes(passed=2)


def test_project_roots_each_get_their_own_helpers_and_run_one_after_another(pytester):
    log = pytester.path / "times.txt"
    for name, value, fails in (("a", 1, False), ("b", 2, True)):
        root = pytester.path / name
        root.mkdir()
        (root / "pyproject.toml").write_text("")
        (root / "helpers.py").write_text(f"VALUES = [{value}]\nNAME = {name!r}\nFAILS = {fails}\n")
        zestfile(
            pytester,
            f"""
            import time
            import helpers
            from zest import test, each, TaskFailed

            @test
            def t(n: int = each(helpers.VALUES)):
                with open({str(log)!r}, "a") as f:
                    f.write(f"{{helpers.NAME}} start {{time.time()}}\\n")
                time.sleep(0.3)
                with open({str(log)!r}, "a") as f:
                    f.write(f"{{helpers.NAME}} end {{time.time()}}\\n")
                if helpers.FAILS:
                    raise TaskFailed(f"{{helpers.NAME}} failed")
            """,
            name,
        )
    result = pytester.runpytest_subprocess("-v")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*a/Zestfile.py::t[[]n=1] PASSED*", "*b/Zestfile.py::t[[]n=2] FAILED*"])
    assert "b failed" in result.stdout.str() and "a failed" not in result.stdout.str()
    times = {}
    for line in log.read_text().splitlines():
        name, what, stamp = line.split()
        times.setdefault(name, {})[what] = float(stamp)
    assert times["a"]["end"] <= times["b"]["start"]


def test_a_failing_source_doesnt_leave_its_failure_on_the_next_test_that_fails_differently(pytester):
    zestfile(
        pytester,
        """
        from zest import test, each, source, TaskFailed

        @source
        def seeds():
            raise TaskFailed("source boom")

        @test
        def one(seed: int = each(seeds)):
            pass

        @test
        def two(width: int):
            pass
        """,
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=2)
    text = result.stdout.str()
    assert text.count("source boom") == 1
    assert "needs a value for `width`" in text
    assert "two -> seeds" not in text


def test_pytests_per_item_log_finish_hook_is_called_for_each_zest_test(pytester):
    zestfile(pytester, SWEEP)
    pytester.makeconftest(
        """
        def pytest_runtest_logfinish(nodeid):
            print("FINISHED", nodeid)
        """
    )
    result = pytester.runpytest_subprocess("-s")
    finished = re.findall(r"FINISHED (\S+)", result.stdout.str())
    assert sorted(finished) == [f"Zestfile.py::sim_passes[seed={seed}]" for seed in range(3)]


def test_a_failed_ordinary_test_with_x_stops_before_the_zest_tests(pytester):
    pytester.makepyfile(test_a_plain="def test_plain():\n    assert False\n")
    zestfile(pytester, "from zest import test\n\n@test\ndef zesty():\n    pass\n")
    result = pytester.runpytest_subprocess("-x")
    result.assert_outcomes(failed=1)


def test_a_conftest_that_asks_to_stop_during_an_ordinary_test_stops_before_the_zest_tests(pytester):
    marker = pytester.path / "ran.txt"
    pytester.makepyfile(test_a_plain="def test_plain():\n    pass\n")
    zestfile(
        pytester,
        f"""
        from zest import test

        @test
        def zesty():
            open({str(marker)!r}, "w").close()
        """,
    )
    pytester.makeconftest(
        """
        def pytest_runtest_teardown(item):
            item.session.shouldstop = "stopped by conftest"
        """
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(passed=1)
    assert "stopped by conftest" in result.stdout.str()
    assert not marker.exists()


def test_a_collection_error_stops_the_run_unless_told_to_continue(pytester):
    zestfile(pytester, "raise RuntimeError('broken top level')\n", "bad")
    zestfile(pytester, "from zest import test\n\n@test\ndef good():\n    pass\n", "good")
    stopped = pytester.runpytest_subprocess()
    assert stopped.ret != 0 and "Interrupted: 1 error during collection" in stopped.stdout.str()
    assert "passed" not in stopped.stdout.str().splitlines()[-1]
    carried_on = pytester.runpytest_subprocess("--continue-on-collection-errors")
    carried_on.assert_outcomes(passed=1, errors=1)


def test_a_module_fixture_of_ordinary_tests_is_set_up_once_around_zest_tests(pytester):
    pytester.makepyfile(
        test_fixture="""
        import pytest

        @pytest.fixture(scope="module")
        def shared():
            print("SETUP")
            yield
            print("TEARDOWN")

        def test_one(shared):
            pass

        def test_two(shared):
            pass
        """
    )
    zestfile(pytester, "from zest import test\n\n@test\ndef zesty():\n    pass\n")
    result = pytester.runpytest_subprocess("-s")
    result.assert_outcomes(passed=3)
    assert result.stdout.str().count("SETUP") == 1 and result.stdout.str().count("TEARDOWN") == 1


def test_pytests_own_run_loop_stays_in_place_when_there_are_no_zest_tests(pytester):
    pytester.makepyfile(test_plain="def test_plain():\n    pass\n")
    pytester.makeconftest(
        """
        def pytest_runtestloop(session):
            print("CONFTEST LOOP")
        """
    )
    result = pytester.runpytest_subprocess("-s")
    assert "CONFTEST LOOP" in result.stdout.str()


def test_under_xdist_the_zest_tests_fail_with_a_message_instead_of_breaking_the_run(pytester):
    zestfile(pytester, "from zest import test\n\n@test\ndef zesty():\n    pass\n")
    result = pytester.runpytest_subprocess("-n", "2")
    text = result.stdout.str() + result.stderr.str()
    assert "INTERNALERROR" not in text
    result.assert_outcomes(failed=1)
    assert "run in the Zest plugin's run loop" in text


def test_a_failing_task_of_the_same_name_in_two_zestfiles_of_one_root_is_reported_for_each(pytester):
    pytester.makepyprojecttoml("[tool.zest]\n")
    for directory in ("x", "y"):
        zestfile(
            pytester,
            f"""
            from zest import test, TaskFailed

            def build():
                raise TaskFailed("boom {directory}")

            @test
            def check(b=needs_build):
                pass
            """.replace("needs_build", "needs(build)").replace(
                "from zest import test,", "from zest import test, needs,"
            ),
            directory=directory,
        )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(errors=2)
    text = result.stdout.str()
    for directory in ("x", "y"):
        assert text.count(f"boom {directory}") == 1
        assert f"{directory}:build" in text


def test_a_skipped_zest_test_under_xdist_doesnt_break_the_run(pytester):
    zestfile(
        pytester,
        """
        from zest import test, mark

        @mark.skip(reason="not here")
        @test
        def skipped():
            pass
        """,
    )
    result = pytester.runpytest_subprocess("-n", "2")
    assert "INTERNALERROR" not in result.stdout.str() + result.stderr.str()


def test_a_directory_below_the_root_with_installed_packages_keeps_them_when_imports_are_isolated(pytester):
    site = pytester.path / ".venv" / "site"
    site.mkdir(parents=True)
    (site / "thirdparty.py").write_text("VALUE = 1\n")
    zestfile(
        pytester,
        f"""
        import sys
        sys.path.insert(0, {str(site)!r})
        import thirdparty
        from zest import test

        @test
        def check():
            pass
        """,
    )
    (pytester.path / "test_after.py").write_text(
        f"import sys\nsys.path.insert(0, {str(site)!r})\nimport thirdparty\n\ndef test_it():\n    assert thirdparty.VALUE == 1\n"
    )
    result = pytester.runpytest_subprocess()
    result.assert_outcomes(passed=2)
