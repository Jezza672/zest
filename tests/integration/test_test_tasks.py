"""docs/Zestfiles.md, "# Tests": `@test` tasks, run with `zest`.

The pytest plugin is covered in test_pytest_plugin.py.
"""


def sim_zestfile(bad_seeds=()) -> str:
    """The doc's `sim` / `sim_passes` / `regression` example, swept over 3 seeds instead of 100.

    `sim` passes unless its seed is in `bad_seeds`.
    """
    return """
        from types import SimpleNamespace
        from zest import needs, each, test, Out, TaskFailed
        from zest_testing import record

        BAD_SEEDS = BAD_SEEDS_VALUE

        def sim(seed: int = 1, *, out: Out):
            record("sim", seed=seed)
            (out / "sim.log").write_text(f"seed {seed}")
            return SimpleNamespace(passed=seed not in BAD_SEEDS, summary=f"seed {seed} did not pass")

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
            failed = [key.seed for key, r in runs.items() if not r.passed]
            if len(failed) > 2:
                raise TaskFailed(f"seeds {failed} failed")
    """.replace("BAD_SEEDS_VALUE", repr(set(bad_seeds)))


class TestTestIsATask:
    """Mark a task as a test with `@test` ... A test is a task, so `zest sim_passes` runs it."""

    def test_zest_runs_a_test(self, project):
        """ "A test is a task, so `zest sim_passes` runs it." (all the points of the sweep)"""
        project.zestfile(sim_zestfile())
        r = project.zest("sim_passes")
        assert r.ok, r
        assert sorted(e["seed"] for e in project.events("sim_passes")) == [0, 1, 2]

    def test_zest_runs_one_point_of_a_test(self, project):
        """ "A test is a task, so `zest sim_passes` runs it." One point, given as `seed=1`, runs only that point and its `sim`."""
        project.zestfile(sim_zestfile())
        r = project.zest("sim_passes", "seed=1")
        assert r.ok, r
        assert [e["seed"] for e in project.events("sim_passes")] == [1]
        assert [e["seed"] for e in project.events("sim")] == [1]

    def test_a_point_uses_the_run_of_its_dependency_with_the_same_value(self, project):
        """ "`sim_passes` has its own `seed` parameter, so `sim_passes` with `seed=3` uses the `sim` run
        with `seed=3`." - here `seed=2`: a `sim` run made on its own is the one the test uses."""
        project.zestfile(sim_zestfile())
        first = project.zest("sim", "seed=2")
        assert first.ok, first
        assert [e["seed"] for e in project.events("sim")] == [2]
        second = project.zest("sim_passes", "seed=2")
        assert second.ok, second
        assert [e["seed"] for e in project.events("sim")] == [2]  # restored, not run again
        assert [e["seed"] for e in project.events("sim_passes")] == [2]

    def test_each_point_uses_its_own_run(self, project):
        """ "`sim_passes` with `seed=3` uses the `sim` run with `seed=3`.\" - a bad run fails only its own point."""
        project.zestfile(sim_zestfile(bad_seeds={1}))
        good = project.zest("sim_passes", "seed=0")
        assert good.ok, good
        bad = project.zest("sim_passes", "seed=1")
        assert not bad.ok, bad
        assert "seed 1 did not pass" in bad.output

    def test_failing_test_fails_the_invocation(self, project):
        """ "A task fails if it raises an exception." A `@test` that raises `TaskFailed` fails the run."""
        project.zestfile(sim_zestfile(bad_seeds={1}))
        r = project.zest("sim_passes", "seed=1")
        assert not r.ok, r
        assert "seed 1 did not pass" in r.output

    def test_fan_out_test_judges_every_point(self, project):
        """`regression`: "One test covering every seed." It fails only if more than 2 seeds fail."""
        project.zestfile(sim_zestfile(bad_seeds={1}))
        r = project.zest("regression")
        assert r.ok, r
        assert [e["seeds"] for e in project.events("regression")] == [[0, 1, 2]]

    def test_fan_out_test_fails_when_too_many_points_fail(self, project):
        """`regression`: "if len(failed) > 2: raise TaskFailed(...)"."""
        project.zestfile(sim_zestfile(bad_seeds={0, 1, 2}))
        r = project.zest("regression")
        assert not r.ok, r
        assert "seeds [0, 1, 2] failed" in r.output

    def test_one_bad_point_fails_only_its_own_test(self, project):
        """ "One test per seed." One bad seed fails that seed's test; `regression` still passes."""
        project.zestfile(sim_zestfile(bad_seeds={1}))
        r = project.zest("sim_passes", "regression", "--keep-going")
        assert not r.ok, r
        assert "seed 1 did not pass" in r.output
        assert sorted(e["seed"] for e in project.events("sim_passes")) == [0, 1, 2]
        assert project.count("regression") == 1


class TestTestImpliesCached:
    """`@test` implies `@cached`: a test that passed is skipped while its inputs haven't changed."""

    def test_passed_test_is_skipped_next_time(self, project):
        """ "`@test` implies `@cached`: a test that passed is skipped while its inputs haven't changed.\""""
        project.zestfile("""
            from zest import test
            from zest_testing import record

            @test
            def lint_ok():
                record("lint_ok")
        """)
        first = project.zest("lint_ok")
        assert first.ok, first
        second = project.zest("lint_ok")
        assert second.ok, second
        assert project.count("lint_ok") == 1

    def test_test_reruns_when_an_input_changes(self, project):
        """ "a test that passed is skipped while its inputs haven't changed." Once an input changes it runs again."""
        project.write("lint.cfg", "strict = false\n")
        project.zestfile("""
            from pathlib import Path
            from zest import test
            from zest_testing import record

            @test
            def lint_ok(cfg: Path = Path("lint.cfg")):
                record("lint_ok", cfg=cfg.read_text())
        """)
        assert project.zest("lint_ok").ok
        assert project.zest("lint_ok").ok
        assert project.count("lint_ok") == 1

        project.write("lint.cfg", "strict = true\n")
        r = project.zest("lint_ok")
        assert r.ok, r
        assert [e["cfg"] for e in project.events("lint_ok")] == ["strict = false\n", "strict = true\n"]

    def test_failed_test_is_not_skipped(self, project):
        """Only "a test that passed is skipped": one that failed runs again with the same inputs."""
        # Environment variables aren't inputs, so the outcome can be changed without changing the inputs.
        project.zestfile("""
            import os
            from zest import test, TaskFailed
            from zest_testing import record

            @test
            def lint_ok():
                record("lint_ok")
                if os.environ.get("LINT_SHOULD_FAIL"):
                    raise TaskFailed("lint failed")
        """)
        failed = project.zest("lint_ok", env={"LINT_SHOULD_FAIL": "1"})
        assert not failed.ok, failed
        passed = project.zest("lint_ok")
        assert passed.ok, passed
        assert project.count("lint_ok") == 2

        skipped = project.zest("lint_ok")
        assert skipped.ok, skipped
        assert project.count("lint_ok") == 2

    def test_same_task_without_test_runs_every_time(self, project):
        """Control for the tests above: the difference comes from `@test`."""
        project.zestfile("""
            from zest_testing import record

            def lint_plain():
                record("lint_plain")
        """)
        assert project.zest("lint_plain").ok
        assert project.zest("lint_plain").ok
        assert project.count("lint_plain") == 2


class TestTestsShareDependencyRuns:
    """In the example, `sim_passes` and `regression` share the same 100 `sim` runs."""

    def test_in_one_invocation(self, project):
        """ "`sim_passes` and `regression` share the same 100 `sim` runs." (one invocation)"""
        project.zestfile(sim_zestfile())
        r = project.zest("sim_passes", "regression")
        assert r.ok, r
        assert sorted(e["seed"] for e in project.events("sim")) == [0, 1, 2]
        assert project.count("sim_passes") == 3
        assert project.count("regression") == 1

    def test_across_invocations(self, project):
        """ "`sim_passes` and `regression` share the same 100 `sim` runs." (the second invocation restores them)"""
        project.zestfile(sim_zestfile())
        first = project.zest("regression")
        assert first.ok, first
        second = project.zest("sim_passes")
        assert second.ok, second
        assert sorted(e["seed"] for e in project.events("sim")) == [0, 1, 2]
        assert project.count("sim_passes") == 3
