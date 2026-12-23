"""The session behind the pytest plugin: which points a Zestfile has and how each one ends (wiki Architecture §8)."""

import textwrap
from pathlib import Path

import pytest

from zest.session.pytest_session import ItemResult, PytestSession, Verdict


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user's cache and home out of the test."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))


@pytest.fixture
def project(tmp_path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    return root


def write(project: Path, source: str, directory: str = ".") -> str:
    path = project / directory / "Zestfile.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))
    return str(path)


def session_for(project: Path, rerun: bool = False) -> PytestSession:
    return PytestSession(str(project), str(project), rerun)


def run(session: PytestSession, points) -> dict[str, ItemResult]:
    """Run points and give each one's result by its task and label, in the order they were reported."""
    found: dict[str, ItemResult] = {}

    def report(point, result):
        found[f"{point.task}[{point.label}]" if point.label else point.task] = result

    session.run(points, report)
    return found


SWEEP = """
    from zest import test, each, needs, source

    def sim(seed: int = 1):
        return seed

    @test
    def sim_passes(seed: int = each(range(3)), result=needs(sim)):
        pass

    @test
    def regression(runs=needs(sim, seed=each(range(3)))):
        pass

    def chore():
        pass
"""


def test_a_test_that_sweeps_its_own_parameter_has_a_point_for_each_value(project):
    path = write(project, SWEEP)
    points = session_for(project).collect(path)
    assert [(p.task, p.label) for p in points if p.task == "sim_passes"] == [
        ("sim_passes", "seed=0"),
        ("sim_passes", "seed=1"),
        ("sim_passes", "seed=2"),
    ]


def test_a_test_that_depends_on_a_fan_out_is_one_point(project):
    path = write(project, SWEEP)
    points = session_for(project).collect(path)
    assert [(p.task, p.label) for p in points if p.task == "regression"] == [("regression", "")]


def test_only_tests_are_collected(project):
    path = write(project, SWEEP)
    assert {p.task for p in session_for(project).collect(path)} == {"sim_passes", "regression"}


def test_points_are_in_definition_order_with_the_root_and_the_zestfile(project):
    path = write(project, SWEEP)
    points = session_for(project).collect(path)
    assert [p.task for p in points] == ["sim_passes"] * 3 + ["regression"]
    assert {(p.root, p.zestfile) for p in points} == {(str(project), path)}


def test_a_test_that_sweeps_over_a_source_has_a_point_for_each_value_the_source_gives(project):
    path = write(
        project,
        """
        from zest import test, each, source

        @source
        def seeds():
            return [4, 7]

        @test
        def swept(seed: int = each(seeds)):
            pass
        """,
    )
    assert [p.label for p in session_for(project).collect(path)] == ["seed=4", "seed=7"]


def test_several_swept_parameters_are_listed_in_the_order_of_the_parameters(project):
    path = write(
        project,
        """
        from zest import test, each

        @test
        def grid(a: int = each(range(2)), b: str = each(["x", "y"]), fixed: int = 5):
            pass
        """,
    )
    assert [p.label for p in session_for(project).collect(path)] == ["a=0,b=x", "a=0,b=y", "a=1,b=x", "a=1,b=y"]


def test_a_test_that_sweeps_over_a_task_is_one_point_that_reports_an_error(project):
    path = write(
        project,
        """
        from zest import test, each

        def produce():
            return [1, 2]

        @test
        def over_task(n: int = each(produce)):
            pass
        """,
    )
    session = session_for(project)
    [point] = session.collect(path)
    assert (point.task, point.label) == ("over_task", "")
    found = run(session, [point])
    assert found["over_task"].verdict == Verdict.ERROR
    assert "can't be known until `produce` has run" in found["over_task"].message


def test_a_test_with_a_parameter_that_has_no_value_is_one_point_that_reports_an_error(project):
    path = write(
        project,
        """
        from zest import test

        @test
        def needs_value(width: int):
            pass
        """,
    )
    session = session_for(project)
    [point] = session.collect(path)
    found = run(session, [point])
    assert found["needs_value"].verdict == Verdict.ERROR
    assert "needs a value for `width`" in found["needs_value"].message


def test_tests_another_zestfile_defines_are_not_collected_from_the_one_that_includes_it(project):
    write(
        project,
        """
        from zest import test

        @test
        def lib_test():
            pass
        """,
        "lib",
    )
    path = write(
        project,
        """
        from zest import test, include

        lib = include("lib")
        handed = include("lib").lib_test

        @test
        def own_test():
            pass
        """,
    )
    assert [p.task for p in session_for(project).collect(path)] == ["own_test"]


def test_marks_of_a_task_are_on_its_points(project):
    path = write(
        project,
        """
        import pytest
        from zest import test, mark

        @pytest.mark.slow
        @mark.nightly
        @test
        def marked():
            pass
        """,
    )
    [point] = session_for(project).collect(path)
    assert [m.name for m in point.marks] == ["nightly", "slow"]


def test_a_zestfile_that_cant_be_loaded_is_an_error(project):
    from zest.core.errors import UsageError

    path = write(project, "raise RuntimeError('broken top level')\n")
    with pytest.raises(UsageError, match="broken top level"):
        session_for(project).collect(path)


def test_a_passing_test_is_passed_and_then_cached(project):
    path = write(
        project,
        """
        from zest import test

        @test
        def stable():
            pass
        """,
    )
    first = session_for(project)
    [point] = first.collect(path)
    result = run(first, [point])["stable"]
    assert result.verdict == Verdict.PASSED and not result.cached
    again = session_for(project)
    [point] = again.collect(path)
    result = run(again, [point])["stable"]
    assert result.verdict == Verdict.PASSED and result.cached and result.duration == 0.0


def test_rerun_runs_a_cached_test_again(project):
    path = write(
        project,
        """
        from zest import test

        @test
        def stable():
            pass
        """,
    )
    for rerun, cached in ((False, False), (False, True), (True, False)):
        session = session_for(project, rerun)
        [point] = session.collect(path)
        assert run(session, [point])["stable"].cached is cached


def test_a_test_that_raises_failed_with_the_end_of_its_log(project):
    path = write(
        project,
        """
        from zest import test, TaskFailed

        @test
        def broken():
            print("before the end")
            raise TaskFailed("nope")
        """,
    )
    session = session_for(project)
    [point] = session.collect(path)
    result = run(session, [point])["broken"]
    assert result.verdict == Verdict.FAILED
    [failure] = result.failures
    assert failure.chain == () and not failure.repeated
    assert failure.failed.error.message == "nope"
    assert failure.failed.rerun.task == "broken"
    assert "before the end" in failure.log


def test_a_test_whose_dependency_failed_is_an_error_naming_it_and_only_the_first_has_the_report(project):
    path = write(
        project,
        """
        from zest import test, needs, TaskFailed

        def base_setup():
            print("base log")
            raise TaskFailed("base exploded")

        @test
        def first(b=needs(base_setup)):
            pass

        @test
        def second(b=needs(base_setup)):
            pass

        @test
        def unrelated():
            pass
        """,
    )
    session = session_for(project)
    points = session.collect(path)
    found = run(session, points)
    assert found["unrelated"].verdict == Verdict.PASSED
    first, second = found["first"], found["second"]
    assert first.verdict == second.verdict == Verdict.ERROR
    [first_failure] = first.failures
    [second_failure] = second.failures
    assert first_failure.failed.task == "base_setup"
    assert first_failure.chain == ("first",) and second_failure.chain == ("second",)
    assert not first_failure.repeated and second_failure.repeated
    assert "base log" in first_failure.log and second_failure.log == ""


def test_the_test_that_failed_has_the_report_and_a_test_that_needs_it_refers_to_it(project):
    path = write(
        project,
        """
        from zest import test, needs, TaskFailed

        @test
        def base_test():
            raise TaskFailed("base test failed")

        @test
        def uses_test(b=needs(base_test)):
            pass
        """,
    )
    session = session_for(project)
    found = run(session, list(reversed(session.collect(path))))
    [own] = found["base_test"].failures
    [other] = found["uses_test"].failures
    assert found["base_test"].verdict == Verdict.FAILED and not own.repeated
    assert found["uses_test"].verdict == Verdict.ERROR and other.repeated
    assert other.chain == ("uses_test",)


def test_only_the_selected_points_run_and_what_they_need(project):
    marker = project / "ran.txt"
    path = write(
        project,
        f"""
        from zest import test, each, needs

        def sim(seed: int = 1):
            with open({str(marker)!r}, "a") as f:
                f.write(f"sim{{seed}} ")
            return seed

        @test
        def sim_passes(seed: int = each(range(3)), result=needs(sim)):
            with open({str(marker)!r}, "a") as f:
                f.write(f"test{{seed}} ")
        """,
    )
    session = session_for(project)
    points = session.collect(path)
    found = run(session, [points[2]])
    assert list(found) == ["sim_passes[seed=2]"] and found["sim_passes[seed=2]"].verdict == Verdict.PASSED
    assert sorted(marker.read_text().split()) == ["sim2", "test2"]


def test_a_failing_test_doesnt_stop_the_others(project):
    (project / "pyproject.toml").write_text("[tool.zest]\ncpus = 1\n")  # one test at a time, the failing one first
    path = write(
        project,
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
    session = session_for(project)
    found = run(session, session.collect(path))
    assert found["a_bad"].verdict == Verdict.FAILED
    assert found["b_good"].verdict == found["c_good"].verdict == Verdict.PASSED


def test_an_exception_from_the_report_stops_the_run_and_passes_through(project):
    path = write(
        project,
        """
        from zest import test

        @test
        def one():
            pass

        @test
        def two():
            pass
        """,
    )
    session = session_for(project)
    points = session.collect(path)
    seen = []

    class Stop(Exception):
        pass

    def report(point, result):
        seen.append(point.task)
        raise Stop

    with pytest.raises(Stop):
        session.run(points, report)
    assert len(seen) == 1


def test_a_check_error_is_reported_as_an_error_of_every_selected_point(project):
    path = write(
        project,
        """
        from zest import test, creates

        @test
        @creates("shared.txt")
        def first():
            open("shared.txt", "w").close()

        @test
        @creates("shared.txt")
        def second():
            open("shared.txt", "w").close()
        """,
    )
    session = session_for(project)
    found = run(session, session.collect(path))
    assert set(found) == {"first", "second"}
    assert all(r.verdict == Verdict.ERROR and "shared.txt" in r.message for r in found.values())


def test_runs_whose_values_read_the_same_are_told_apart_and_each_runs(project):
    marker = project / "ran.txt"
    path = write(
        project,
        f"""
        from zest import test, each

        @test
        def t(n=each([1, "1"])):
            with open({str(marker)!r}, "a") as f:
                f.write(repr(n) + " ")
        """,
    )
    session = session_for(project)
    points = session.collect(path)
    labels = [p.label for p in points]
    assert len(set(labels)) == 2 and all(label.startswith("n=1_") for label in labels)
    found = run(session, points)
    assert [r.verdict for r in found.values()] == [Verdict.PASSED, Verdict.PASSED]
    assert sorted(marker.read_text().split()) == ["'1'", "1"]


def test_a_line_break_in_a_swept_value_isnt_in_the_label(project):
    path = write(
        project,
        """
        from zest import test, each

        @test
        def t(text=each(["a\\nb"])):
            pass
        """,
    )
    [point] = session_for(project).collect(path)
    assert "\n" not in point.label and point.label.startswith("text=")


def test_a_test_that_needs_two_failing_dependencies_reports_both(project):
    path = write(
        project,
        """
        from zest import test, needs, TaskFailed

        def d1():
            raise TaskFailed("d1 exploded")

        def d2():
            raise TaskFailed("d2 exploded")

        @test
        def t(a=needs(d1), b=needs(d2)):
            pass
        """,
    )
    session = session_for(project)
    reported = []
    session.run(session.collect(path), lambda point, result: reported.append(result))
    [result] = reported
    assert result.verdict == Verdict.ERROR
    assert sorted(f.failed.task for f in result.failures) == ["d1", "d2"]
    assert all(f.chain == ("t",) and not f.repeated for f in result.failures)


def test_a_test_that_needs_a_fan_out_with_several_failing_points_reports_every_failure(project):
    path = write(
        project,
        """
        from zest import test, needs, each, TaskFailed

        def sim(seed: int = 1):
            if seed != 1:
                raise TaskFailed(f"seed {seed} broke")
            return seed

        @test
        def regression(runs=needs(sim, seed=each(range(4)))):
            pass
        """,
    )
    session = session_for(project)
    found = run(session, session.collect(path))
    failures = found["regression"].failures
    assert sorted(f.failed.error.message for f in failures) == ["seed 0 broke", "seed 2 broke", "seed 3 broke"]


def test_a_source_that_passes_at_collection_and_fails_at_the_run_is_shown_in_full_once(project):
    switch = project / "broken"
    path = write(
        project,
        f"""
        import os
        from zest import test, each, source, TaskFailed

        @source
        def seeds():
            if os.path.exists({str(switch)!r}):
                raise TaskFailed("source boom")
            return [1, 2]

        @test
        def one(seed: int = each(seeds)):
            pass

        @test
        def two(seed: int = each(seeds)):
            pass
        """,
    )
    session = session_for(project)
    points = session.collect(path)
    assert len(points) == 4
    switch.write_text("")
    found = run(session, points)
    assert all(r.verdict == Verdict.ERROR for r in found.values())
    failures = [f for r in found.values() for f in r.failures]
    assert {f.failed.task for f in failures} == {"seeds"}
    assert [f.repeated for f in failures].count(False) == 1
    assert next(iter(found.values())).failures[0].repeated is False


def test_a_point_missing_from_the_sources_values_at_the_run_is_an_error_that_says_so(project):
    values = project / "values.txt"
    values.write_text("1 2")
    path = write(
        project,
        f"""
        from zest import test, each, source

        @source
        def seeds():
            return [int(v) for v in open({str(values)!r}).read().split()]

        @test
        def t(seed: int = each(seeds)):
            pass
        """,
    )
    session = session_for(project)
    points = session.collect(path)
    values.write_text("1 3")
    found = run(session, points)
    assert found["t[seed=1]"].verdict == Verdict.PASSED
    assert found["t[seed=2]"].verdict == Verdict.ERROR
    assert "isn't one of the test's points" in found["t[seed=2]"].message
    assert "didn't run because a run before it failed" not in found["t[seed=2]"].message


def test_a_failing_source_that_two_tests_sweep_is_evaluated_once_and_shown_in_full_once(project):
    counter = project / "evaluations.txt"
    path = write(
        project,
        f"""
        from zest import test, each, source, TaskFailed

        @source
        def seeds():
            with open({str(counter)!r}, "a") as f:
                f.write("x")
            raise TaskFailed("source boom")

        @test
        def one(seed: int = each(seeds)):
            pass

        @test
        def two(seed: int = each(seeds)):
            pass
        """,
    )
    session = session_for(project)
    points = session.collect(path)
    assert counter.read_text() == "x"
    found = run(session, points)
    failures = [f for r in found.values() for f in r.failures]
    assert [f.repeated for f in failures] == [False, True]
    assert [f.chain for f in failures] == [("one",), ("two",)]


def test_a_source_two_tests_sweep_is_evaluated_once_while_collecting(project):
    counter = project / "evaluations.txt"
    path = write(
        project,
        f"""
        from zest import test, each, source

        @source
        def seeds():
            with open({str(counter)!r}, "a") as f:
                f.write("x")
            return [1, 2]

        @test
        def one(seed: int = each(seeds)):
            pass

        @test
        def two(seed: int = each(seeds)):
            pass
        """,
    )
    assert len(session_for(project).collect(path)) == 4
    assert counter.read_text() == "x"


def test_the_rerun_command_of_a_failing_source_in_a_subdirectory_names_the_directory(project):
    path = write(
        project,
        """
        from zest import test, each, source, TaskFailed

        @source
        def seeds():
            raise TaskFailed("source boom")

        @test
        def t(seed: int = each(seeds)):
            pass
        """,
        "sub",
    )
    session = session_for(project)
    found = run(session, session.collect(path))
    [failure] = found["t"].failures
    assert failure.failed.rerun.task == "sub:seeds"


def test_a_warning_that_collecting_or_running_gives_goes_to_the_function_the_session_was_given(project):
    path = write(
        project,
        """
        from zest import test
        from zest.exec import capture

        @test
        def t():
            capture.warn("a task warning")
        """,
    )
    warned = []
    session = PytestSession(str(project), str(project), False, warned.append)
    run(session, session.collect(path))
    assert warned == ["a task warning"]


def test_the_helper_modules_of_one_project_root_dont_reach_another(project, tmp_path):
    import sys

    paths = list(sys.path)
    points = {}
    for name, value in (("a", 1), ("b", 2)):
        root = tmp_path / name
        root.mkdir()
        (root / "pyproject.toml").write_text("")
        (root / "helpers.py").write_text(f"VALUES = [{value}]\n")
        zestfile = write(
            root,
            """
            import helpers
            from zest import test, each

            @test
            def t(n: int = each(helpers.VALUES)):
                pass
            """,
        )
        points[name] = [p.label for p in PytestSession(str(root), str(root), False).collect(zestfile)]
    assert points == {"a": ["n=1"], "b": ["n=2"]}
    assert sys.path == paths and "helpers" not in sys.modules
