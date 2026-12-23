"""The pytest plugin's items, marks and outcomes, checked through pytester (wiki Architecture §8, pytest plugin)."""

import os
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
    lines = [line for line in result.stdout.lines if "PASSED" in line]
    assert len(lines) == 3 and all("Zestfile.py::sim_passes[seed=" in line for line in lines)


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
    zestfile(
        pytester,
        """
        from zest import test, TaskFailed

        @test
        def bad():
            raise TaskFailed("bad")

        @test
        def good():
            pass
        """,
    )
    pytester.runpytest_subprocess().assert_outcomes(passed=1, failed=1)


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


def test_loading_the_plugin_imports_none_of_the_session_executor_or_state_layers(tmp_path):
    done = run_python("import zest.surfaces.pytest_plugin", tmp_path)
    assert done.returncode == 0, done.stderr
    heavy = [
        line
        for line in done.stderr.splitlines()
        if line.split("|")[-1].strip().startswith(("zest.session", "zest.exec", "zest.state"))
    ]
    assert not heavy


def test_a_pytest_run_without_a_zestfile_loads_none_of_the_session_executor_or_state_layers(pytester, monkeypatch):
    monkeypatch.setenv("PYTHONPROFILEIMPORTTIME", "1")
    pytester.makepyfile(test_plain="def test_plain():\n    pass\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=1)
    imported = [line.split("|")[-1].strip() for line in result.stderr.lines if "|" in line]
    assert "zest.core.ir" in imported  # the plugin loaded, and its own imports are logged
    assert not [m for m in imported if m.startswith(("zest.session", "zest.exec", "zest.state"))]
