"""When and where sources are evaluated: in a worker, before the fan-outs that wait for them expand."""

import os

PLUGIN_ENV = "PYTHONPATH"

CHAIN = """
    from zest import each, needs, source
    from zest_testing import record

    @source
    def gen() -> list[int]:
        record("gen")
        return [1, 2, 3]

    @source
    def mid(xs=needs(gen)) -> list[int]:
        record("mid")
        return [x * 10 for x in xs]

    @source
    def top_source(xs=needs(mid)) -> list[int]:
        record("top_source")
        return [x + 1 for x in xs]

    def prove(v: int):
        record("prove", v=v)

    def all_of_them(runs=needs(prove, v=each(top_source))):
        record("all_of_them")
"""


class TestChainsOfSources:
    def test_a_chain_of_three_sources_under_each_is_planned_with_its_count(self, project):
        project.zestfile(CHAIN)
        r = project.zest("all_of_them", "--plan")
        assert r.ok, r
        line = next(ln for ln in r.out.splitlines() if " ".join(ln.split()).startswith("prove"))
        assert "prove × 3" in " ".join(line.split()) and "?" not in line
        assert (project.count("gen"), project.count("mid"), project.count("top_source")) == (1, 1, 1)
        assert project.count("prove") == 0 and project.count("all_of_them") == 0

    def test_a_chain_of_three_sources_under_each_runs_every_point_once(self, project):
        project.zestfile(CHAIN)
        r = project.zest("all_of_them")
        assert r.ok, r
        assert sorted(e["v"] for e in project.events("prove")) == [11, 21, 31]
        assert (project.count("gen"), project.count("mid"), project.count("top_source")) == (1, 1, 1)

    def test_a_source_that_needs_a_source_that_needs_a_task_under_each(self, project):
        project.zestfile("""
            from zest import each, needs, source
            from zest_testing import record

            def gen() -> list[int]:
                record("gen")
                return [1, 2]

            @source
            def mid(xs=needs(gen)) -> list[int]:
                record("mid")
                return [x * 10 for x in xs]

            @source
            def top_source(xs=needs(mid)) -> list[int]:
                record("top_source")
                return [x + 1 for x in xs]

            def prove(v: int):
                record("prove", v=v)

            def all_of_them(runs=needs(prove, v=each(top_source))):
                pass
        """)
        planned = project.zest("all_of_them", "--plan")
        assert planned.ok, planned
        assert "prove × ?" in " ".join(planned.out.split())
        r = project.zest("all_of_them")
        assert r.ok, r
        assert sorted(e["v"] for e in project.events("prove")) == [11, 21]


class TestSourcesRunInAWorker:
    ZESTFILE = """
        import os
        from zest import each, needs, source
        from zest_testing import record

        @source
        def plain() -> str:
            record("plain", pid=os.getpid(), ppid=os.getppid())
            return "x"

        @source
        def values() -> list[int]:
            record("values", pid=os.getpid(), ppid=os.getppid())
            return [1, 2]

        def use(p=needs(plain)):
            record("use", pid=os.getpid(), ppid=os.getppid())

        def point(v: int):
            pass

        def fan(runs=needs(point, v=each(values))):
            record("fan", pid=os.getpid(), ppid=os.getppid())
    """

    def test_a_source_isnt_run_in_the_invoker(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("use").ok
        (source,), (task,) = project.events("plain"), project.events("use")
        assert source["pid"] != task["ppid"]
        assert source["ppid"] == task["ppid"]

    def test_a_source_that_feeds_each_isnt_run_in_the_invoker(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("fan").ok
        (source,), (task,) = project.events("values"), project.events("fan")
        assert source["pid"] != task["ppid"]
        assert source["ppid"] == task["ppid"]


class TestFailingSources:
    ZESTFILE = """
        from zest import each, needs, source
        from zest_testing import record

        @source
        def props():
            record("props")
            raise RuntimeError("no props today")

        def prove(prop: str):
            record("prove", prop=prop)

        def fan(runs=needs(prove, prop=each(props))):
            record("fan")

        def independent():
            record("independent")
    """

    def test_a_failure_stops_the_invocation_and_names_the_source_and_the_rerun(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("independent", "fan")
        assert r.code == 1, r
        assert "no props today" in r.output
        assert "zest props" in r.output
        assert project.count("independent") == 0
        assert project.count("prove") == 0 and project.count("fan") == 0

    def test_keep_going_runs_what_doesnt_depend_on_it(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("-k", "fan", "independent")
        assert r.code == 1, r
        assert project.count("independent") == 1
        assert project.count("prove") == 0 and project.count("fan") == 0
        assert "no props today" in r.output

    def test_a_result_that_isnt_a_list_fails_the_task_that_fans_out(self, project):
        project.zestfile("""
            from zest import each, needs, source
            from zest_testing import record

            @source
            def props():
                return 5

            def prove(prop: int):
                record("prove")

            def fan(runs=needs(prove, prop=each(props))):
                record("fan")

            def independent():
                record("independent")
        """)
        r = project.zest("-k", "fan", "independent")
        assert r.code == 1, r
        assert "prove: each(props) needs a list, but source props returned int" in r.output
        assert project.count("independent") == 1
        assert project.count("prove") == 0 and project.count("fan") == 0


class TestSourcesAreEvaluatedOnlyWhenNeeded:
    ZESTFILE = """
        import os
        from pathlib import Path
        from zest import each, needs, source
        from zest_testing import record

        _real = os.scandir
        _HERE = str(Path(__file__).parent)

        def _spy(path=".", *args, **kwargs):
            if isinstance(path, str) and path == _HERE:
                record("glob")
            return _real(path, *args, **kwargs)

        os.scandir = _spy

        configs = source("*.toml")

        @source
        def props():
            record("props")
            return [1, 2]

        def prove(v: int):
            pass

        def fan(runs=needs(prove, v=each(props)), c=needs(configs)):
            pass
    """

    def test_listing_help_and_where_evaluate_no_source(self, project):
        project.zestfile(self.ZESTFILE)
        for args in (["--list"], ["--list", "--all"], ["fan", "--help"], ["fan", "--where"]):
            r = project.zest(*args)
            assert r.ok, (args, r)
        assert project.count("props") == 0
        assert project.count("glob") == 0

    def test_running_it_does_evaluate_them(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("one.toml", "")
        assert project.zest("fan").ok
        assert project.count("props") == 1
        assert project.count("glob") >= 1


class TestPluginSources:
    def _plugin(self, project):
        project.write(
            "vendor/zest_demo_cfg.py",
            """
            from zest import source
            from zest_testing import record

            configs = source("*.toml")

            def make(tag):
                @source
                def made():
                    record("made", tag=tag)
                    return [tag]
                return made

            factory_made = make("from-factory")
            """,
        )
        return f"{project.path('vendor')}{os.pathsep}{project.env[PLUGIN_ENV]}"

    def test_a_plugin_modules_static_source_and_factory_result_are_found_by_a_worker(self, project):
        path = self._plugin(project)
        project.write("one.toml", "")
        project.write("two.toml", "")
        project.zestfile("""
            from zest import needs
            from zest_demo_cfg import configs, factory_made
            from zest_testing import record

            def use(c=needs(configs), m=needs(factory_made)):
                record("use", files=sorted(p.name for p in c), made=m)
        """)
        r = project.zest("use", env={PLUGIN_ENV: path})
        assert r.ok, r
        (event,) = project.events("use")
        assert event["files"] == ["one.toml", "two.toml"]
        assert event["made"] == ["from-factory"]


class TestWhatASourceYieldsToAFanOut:
    ZESTFILE = """
        from zest import each, needs, source
        from zest_testing import record

        @source
        def as_tuple():
            return (1, 2, 2, 3)

        @source
        def as_range():
            return range(3)

        @source
        def as_set():
            return {1, 2}

        @source
        def as_text():
            return "abc"

        def point(v: int):
            record("point", v=v)

        def from_tuple(runs=needs(point, v=each(as_tuple))): pass
        def from_range(runs=needs(point, v=each(as_range))): pass
        def from_set(runs=needs(point, v=each(as_set))): pass
        def from_text(runs=needs(point, v=each(as_text))): pass
    """

    def test_a_tuple_is_swept_and_a_value_that_appears_twice_is_one_point(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_tuple", "--plan")
        assert r.ok, r
        assert "point × 3" in " ".join(r.out.split())
        assert project.zest("from_tuple").ok
        assert sorted(e["v"] for e in project.events("point")) == [1, 2, 3]

    def test_a_range_is_swept_as_its_values(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("from_range").ok
        # The order of the points is checked in tests/unit/test_graph_frontend.py: points can run at once here.
        assert sorted(e["v"] for e in project.events("point")) == [0, 1, 2]

    def test_a_set_is_refused_and_the_author_is_told_to_sort_it(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_set")
        assert r.code == 1, r
        assert "point: each(as_set) needs a list, but source as_set returned set" in r.output
        assert "Sort it" in r.output
        assert project.count("point") == 0

    def test_text_is_refused(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_text")
        assert r.code == 1, r
        assert "needs a list, but source as_text returned str" in r.output


class TestATaskSweepingItsOwnParameterOverASource:
    ZESTFILE = """
        from zest import each, needs, source
        from zest_testing import record

        @source
        def seeds():
            record("seeds")
            return [4, 5, 6]

        def sim(seed: int = each(seeds)):
            record("sim", seed=seed)

        def after(r=needs(sim)):
            record("after")
    """

    def test_the_plan_counts_the_points(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "--plan")
        assert r.ok, r
        assert "sim × 3" in " ".join(r.out.split())

    def test_every_point_runs_and_the_source_is_evaluated_once(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim")
        assert r.ok, r
        assert sorted(e["seed"] for e in project.events("sim")) == [4, 5, 6]
        assert project.count("seeds") == 1

    def test_a_value_given_on_the_command_line_doesnt_evaluate_the_source(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "seed=3")
        assert r.ok, r
        assert [e["seed"] for e in project.events("sim")] == [3]
        assert project.count("seeds") == 0

    def test_where_evaluates_the_source_only_when_the_values_are_swept(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "--where")
        assert r.ok, r
        locations = r.out.split()
        assert len(set(locations)) == 3
        assert all(os.path.isabs(p) and "sim" in p for p in locations)
        assert project.count("seeds") == 1
        assert project.zest("sim", "seed=3", "--where").ok
        assert project.count("seeds") == 1

    def test_a_dependant_of_a_sweep_runs_after_all_its_points(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("after").ok
        assert project.count("sim") == 3 and project.count("after") == 1

    def test_a_source_that_needs_a_task_is_refused_with_a_way_out(self, project):
        # ASSUMPTION: wiki Details page, Sources: the error has exit 2 and says to use `each(...)` on a `needs` link.
        project.zestfile("""
            from zest import each, needs, source

            def producer(): return [1]

            @source
            def seeds(p=needs(producer)): return p

            def sim(seed: int = each(seeds)): pass
        """)
        r = project.zest("sim")
        assert r.code == 2, r
        assert "needs a task" in r.output and "each(...)" in r.output


class TestPlanWhenASourceFails:
    # ASSUMPTION: wiki Details page, Sources: with `--keep-going`, `--plan` shows `failed` for the source and `not run`
    # with the reason `source <name> failed` for what waits for it.

    ZESTFILE = """
        from zest import each, needs, source

        @source
        def props():
            raise RuntimeError("no props today")

        def prove(prop: str): pass
        def fan(runs=needs(prove, prop=each(props))): pass
        def independent(): pass
    """

    def test_without_keep_going_the_failure_is_reported_and_there_is_no_table(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("fan", "--plan")
        assert r.code == 1, r
        assert "no props today" in r.output
        assert r.out == ""

    def test_with_keep_going_the_table_shows_the_source_failed_and_what_waits_on_it(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("-k", "fan", "independent", "--plan")
        assert r.code == 1, r
        rows = {ln.split()[0]: " ".join(ln.split()) for ln in r.out.splitlines()}
        assert "failed" in rows["props"]
        assert "not run" in rows["fan"] and "source props failed" in rows["fan"]
        assert "not run" in rows["prove"] and "source props failed" in rows["prove"]
        assert "independent" in rows and "failed" not in rows["independent"]


class TestPlanWithAFailedSweepSource:
    # ASSUMPTION: wiki Details page, Sources: the `--keep-going` plan wording `source <name> failed`.

    ZESTFILE = """
        from zest import each, source

        @source
        def bad():
            raise RuntimeError("bad source")

        def c(n: int = each(bad)): pass

        def d(): pass
    """

    def test_a_request_that_sweeps_over_the_failed_source_is_shown_as_not_run(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("c", "-k", "--plan")
        assert r.code == 1, r
        assert "KeyError" not in r.output and "internal error" not in r.output
        rows = {ln.split()[0]: " ".join(ln.split()) for ln in r.out.splitlines() if ln.strip()}
        assert "not run" in rows["c"] and "source bad failed" in rows["c"]
        assert "failed" in rows["bad"] and "not run" not in rows["bad"]
        assert len([ln for ln in r.output.splitlines() if ln.split()[:1] == ["c"]]) == 1

    def test_the_other_requests_keep_their_rows(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("c", "d", "-k", "--plan")
        assert r.code == 1, r
        assert "KeyError" not in r.output and "internal error" not in r.output
        rows = {ln.split()[0]: " ".join(ln.split()) for ln in r.out.splitlines() if ln.strip()}
        assert "source bad failed" in rows["c"]
        assert "d" in rows and "failed" not in rows["d"]


class TestNamingASource:
    ZESTFILE = """
        from pathlib import Path
        from zest import source

        @source
        def listing():
            return [Path("a.txt"), "b", 3]

        @source
        def single():
            return {"k": 1}

        configs = source("*.toml")
    """

    def test_a_list_is_printed_one_item_a_line_with_paths_absolute(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("listing")
        assert r.ok, r
        assert r.out.splitlines() == [str(project.path("a.txt")), "b", "3"]

    def test_anything_else_is_printed_as_text(self, project):
        # ASSUMPTION: wiki Details page, Sources: a result that isn't a list or tuple is printed as its text, so a dict
        # appears as its repr.
        project.zestfile(self.ZESTFILE)
        r = project.zest("single")
        assert r.ok, r
        assert r.out.strip() == "{'k': 1}"

    def test_a_static_source_prints_its_files(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("x.toml")
        project.write("y.toml")
        r = project.zest("configs")
        assert r.ok, r
        assert r.out.splitlines() == [str(project.path("x.toml")), str(project.path("y.toml"))]

    def test_a_task_prints_nothing_of_its_result(self, project):
        project.zestfile("def t():\n    return 5\n")
        assert project.zest("t").out.strip() == ""


class TestSourcesNoFanOutWaitsFor:
    ZESTFILE = """
        from zest import needs, source
        from zest_testing import record

        @source
        def settings():
            record("settings")
            raise RuntimeError("no settings today")

        def use(s=needs(settings)):
            record("use")

        def independent():
            record("independent")
    """

    def test_a_failing_source_stops_the_invocation_before_any_task_runs(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("independent", "use")
        assert r.code == 1, r
        assert "no settings today" in r.output
        assert project.count("independent") == 0 and project.count("use") == 0

    def test_a_failing_source_gives_no_plan(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("use", "--plan")
        assert r.code == 1, r
        assert r.out == ""
        assert project.count("settings") == 1

    def test_keep_going_runs_what_doesnt_depend_on_it(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("-k", "independent", "use")
        assert r.code == 1, r
        assert project.count("independent") == 1 and project.count("use") == 0


class TestSourcesSharingADependency:
    def test_two_requested_tasks_that_sweep_over_sources_sharing_a_source(self, project):
        project.zestfile("""
            from zest import each, needs, source
            from zest_testing import record

            @source
            def cfg():
                record("cfg")
                return 2

            @source
            def sa(c=needs(cfg)):
                return list(range(c))

            @source
            def sb(c=needs(cfg)):
                return list(range(c + 1))

            def a(n: int = each(sa)):
                record("a", n=n)

            def b(n: int = each(sb)):
                record("b", n=n)
        """)
        r = project.zest("a", "b")
        assert r.ok, r
        assert sorted(e["n"] for e in project.events("a")) == [0, 1]
        assert sorted(e["n"] for e in project.events("b")) == [0, 1, 2]
        assert project.count("cfg") == 1


class TestAFailedSweepSourceWithKeepGoing:
    ZESTFILE = """
        from zest import each, source
        from zest_testing import record

        @source
        def seeds():
            raise RuntimeError("no seeds today")

        def sim(seed: int = each(seeds)):
            record("sim")

        def independent():
            record("independent")
    """

    def test_without_keep_going_nothing_runs(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "independent")
        assert r.code == 1, r
        assert project.count("independent") == 0 and project.count("sim") == 0

    def test_keep_going_runs_the_independent_task_and_says_the_sweep_wasnt_run(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("-k", "sim", "independent")
        assert r.code == 1, r
        assert "no seeds today" in r.output and "sim not run" in r.output
        assert project.count("independent") == 1 and project.count("sim") == 0


class TestHelpEvaluatesNoSource:
    def test_help_for_a_task_that_sweeps_over_a_source(self, project):
        project.zestfile("""
            from zest import each, source
            from zest_testing import record

            @source
            def seeds():
                record("seeds")
                return [1, 2]

            def sim(seed: int = each(seeds)):
                \"\"\"Simulate.\"\"\"
        """)
        r = project.zest("sim", "--help")
        assert r.ok, r
        assert project.count("seeds") == 0


class TestRerunOfAnUnnamedSource:
    def test_the_rerun_command_is_the_one_of_the_task_that_needs_it(self, project):
        project.zestfile("""
            from zest import needs, source

            def use(c=needs(source("missing.toml"))): pass
        """)
        r = project.zest("use")
        assert r.code == 1, r
        assert "zest use" in r.output
        assert "zest source(" not in r.output and "zest use.c" not in r.output


class TestPathsFromATask:
    def test_a_relative_path_a_task_returns_reaches_its_dependant_as_an_absolute_one(self, project):
        project.zestfile(
            """
            from pathlib import Path
            from zest import needs
            from zest_testing import record

            def make() -> Path:
                Path("made.txt").write_text("x")
                return Path("made.txt")

            def use(p=needs(make)):
                record("use", path=str(p), absolute=p.is_absolute())
            """,
            dir="sub",
        )
        r = project.zest("use", cwd="sub")
        assert r.ok, r
        (event,) = project.events("use")
        assert event["absolute"] and event["path"] == str(project.path("sub/made.txt"))
