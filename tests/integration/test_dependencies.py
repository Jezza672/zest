"""Integration tests for docs/Zestfiles.md, sections `# Dependencies`, `## Choosing a dependency from a
parameter`, `## The graph should always be declared` and `## When a dependency fails`.

Each test or class docstring quotes the sentence(s) of the guide that it checks. Fan-outs (`each`)
are tested in test_fanout.py, apart from the failure behaviour that involves them.
"""


class TestNeeds:
    """ "A task depends on another task by giving one of its parameters the default value `needs(...)`.
    That parameter then receives the dependency's return value" (the `generate` / `greet` example)"""

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, Out

        def generate(*, out: Out) -> Path:
            path = out / "name.txt"
            path.write_text("John")
            return path

        def greet(name_file=needs(generate)):
            print(f"hello, {name_file.read_text()}!")
    """

    def test_docs_example(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("greet")
        assert r.ok, r
        assert "hello, John!" in r.out

    def test_dependency_runs_first(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def first():
                record("first")

            def second(x=needs(first)):
                record("second")
        """)
        assert project.zest("second").ok
        names = [e["name"] for e in project.events() if e["name"] in ("first", "second")]
        assert names == ["first", "second"]

    def test_parameter_receives_the_return_value(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def produce():
                return {"answer": [1, 2, 3]}

            def consume(value=needs(produce)):
                record("consume", value=value)
        """)
        r = project.zest("consume")
        assert r.ok, r
        assert project.events("consume")[0]["value"] == {"answer": [1, 2, 3]}

    def test_dependency_with_no_return_value_gives_none(self, project):
        # ASSUMPTION: a task that returns nothing delivers None.
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def quiet():
                pass

            def consume(value=needs(quiet)):
                record("consume", value=value)
        """)
        assert project.zest("consume").ok
        assert project.events("consume")[0]["value"] is None

    def test_dependency_not_run_if_not_needed(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def first():
                record("first")

            def second(x=needs(first)):
                record("second")

            def other():
                record("other")
        """)
        assert project.zest("other").ok
        assert project.count("other") == 1
        assert project.count("first") == 0 and project.count("second") == 0

    def test_transitive_dependencies_run(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def a():
                record("a")
                return 1

            def b(x=needs(a)):
                record("b", x=x)
                return x + 1

            def c(y=needs(b)):
                record("c", y=y)
        """)
        assert project.zest("c").ok
        assert project.events("c")[0]["y"] == 2


class TestParameterName:
    """ "The parameter can have any name, and `needs` accepts any expression, so tasks from other
    Zestfiles are used the same way: `model=needs(cmodel.build)`." """

    def test_any_parameter_name(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def produce():
                return 7

            def consume(banana=needs(produce), x_9=needs(produce)):
                record("consume", banana=banana, x_9=x_9)
        """)
        assert project.zest("consume").ok
        event = project.events("consume")[0]
        assert event["banana"] == 7 and event["x_9"] == 7

    def test_needs_accepts_an_expression(self, project):
        project.zestfile("""
            from types import SimpleNamespace
            from zest import needs
            from zest_testing import record

            def build():
                return "built"

            tools = SimpleNamespace(build=build)

            def use(model=needs(tools.build)):
                record("use", model=model)
        """)
        r = project.zest("use")
        assert r.ok, r
        assert project.events("use")[0]["model"] == "built"

    def test_task_from_another_zestfile(self, project):
        project.zestfile("""
            from zest import needs, include
            from zest_testing import record

            cmodel = include("cmodel")

            def use(model=needs(cmodel.build)):
                record("use", model=model)
        """)
        project.zestfile(
            """
            from zest_testing import record

            def build():
                record("cmodel-build")
                return "from-cmodel"
        """,
            dir="cmodel",
        )
        r = project.zest("use")
        assert r.ok, r
        assert project.events("use")[0]["model"] == "from-cmodel"
        assert project.count("cmodel-build") == 1


class TestFixingParameters:
    """ "`needs` can also fix some of the dependency's parameters for that one link: def
    compare(small=needs(synth, width=8), large=needs(synth, width=64))" """

    ZESTFILE = """
        from zest import needs
        from zest_testing import record

        def synth(width: int = 32, top: str = "soc"):
            record("synth", width=width, top=top)
            return f"{top}-{width}"

        def compare(small=needs(synth, width=8), large=needs(synth, width=64)):
            record("compare", small=small, large=large)
    """

    def test_each_link_gets_its_own_values(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("compare")
        assert r.ok, r
        event = project.events("compare")[0]
        assert event["small"] == "soc-8"
        assert event["large"] == "soc-64"

    def test_dependency_runs_once_per_distinct_link(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("compare").ok
        assert sorted(e["width"] for e in project.events("synth")) == [8, 64]

    def test_fixed_values_apply_to_one_link_only(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def synth(width: int = 32):
                return width

            def compare(small=needs(synth, width=8), plain=needs(synth)):
                record("compare", small=small, plain=plain)
        """)
        assert project.zest("compare").ok
        event = project.events("compare")[0]
        assert event["small"] == 8 and event["plain"] == 32


class TestPassThrough:
    """ "Any parameter that isn't fixed like this is passed through from the invocation" """

    ZESTFILE = """
        from zest import needs
        from zest_testing import record

        def synth(top: str = "soc", width: int = 32):
            record("synth", top=top, width=width)
            return f"{top}-{width}"

        def compare(small=needs(synth, width=8), large=needs(synth, width=64)):
            record("compare", small=small, large=large)
    """

    def test_unfixed_parameter_comes_from_the_command_line(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("compare", "top=alu")
        assert r.ok, r
        event = project.events("compare")[0]
        assert event["small"] == "alu-8"
        assert event["large"] == "alu-64"

    def test_unfixed_parameter_uses_the_default_otherwise(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("compare").ok
        assert {e["top"] for e in project.events("synth")} == {"soc"}

    def test_parameter_of_the_dependent_passes_through_by_name(self, project):
        """The dependent's own parameter and the dependency's parameter of the same name get the same
        command-line value."""
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def synth(top: str = "soc"):
                return top

            def check(top: str = "soc", netlist=needs(synth)):
                record("check", top=top, netlist=netlist)
        """)
        assert project.zest("check", "top=alu").ok
        event = project.events("check")[0]
        assert event["top"] == "alu" and event["netlist"] == "alu"


class TestDecoratorForm:
    """ "If a dependency has to run first but you don't use its return value, use the decorator form:
    @needs(generate_headers)" """

    ZESTFILE = """
        from zest import needs
        from zest_testing import record

        def generate_headers():
            record("headers")

        @needs(generate_headers)
        def build():
            record("build")
    """

    def test_dependency_runs_before_the_task(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("build")
        assert r.ok, r
        assert [e["name"] for e in project.events()] == ["headers", "build"]

    def test_task_needs_no_parameter_for_it(self, project):
        """`build()` takes no arguments, yet runs."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_failed_dependency_stops_the_task(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def generate_headers():
                raise RuntimeError("no headers")

            @needs(generate_headers)
            def build():
                record("build")
        """)
        assert not project.zest("build").ok
        assert project.count("build") == 0

    def test_decorator_form_passes_unfixed_parameters_through(self, project):
        # ASSUMPTION: the decorator form takes fixed parameters and passes the rest through, like the
        # parameter form ("Any parameter that isn't fixed like this is passed through").
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def gen(top: str = "soc", width: int = 1):
                record("gen", top=top, width=width)

            @needs(gen, width=5)
            def build():
                record("build")
        """)
        assert project.zest("build", "top=alu").ok
        event = project.events("gen")[0]
        assert event["top"] == "alu" and event["width"] == 5


class TestTasksLinkExplicitly:
    """ "Tasks are only ever linked explicitly, not by name. Parameters are different: they *do* link by
    name, because they are command-line names" """

    def test_parameter_named_like_a_task_does_not_link(self, project):
        project.zestfile("""
            from zest_testing import record

            def generate():
                record("generate")
                return "generated"

            def use(generate="plain default"):
                record("use", generate=generate)
        """)
        r = project.zest("use")
        assert r.ok, r
        assert project.count("generate") == 0
        assert project.events("use")[0]["generate"] == "plain default"

    def test_task_with_the_same_name_in_another_zestfile_does_not_link(self, project):
        project.zestfile("""
            from zest import include
            from zest_testing import record

            lib = include("lib")

            def build():
                record("top-build")
        """)
        project.zestfile(
            """
            from zest_testing import record

            def build():
                record("lib-build")
        """,
            dir="lib",
        )
        assert project.zest("build").ok
        assert project.count("top-build") == 1
        assert project.count("lib-build") == 0

    def test_parameters_do_link_by_name(self, project):
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def dep(name: str = "dep-default"):
                record("dep", name=name)

            def top(name: str = "top-default", d=needs(dep)):
                record("top", name=name)
        """)
        assert project.zest("top", "name=shared").ok
        assert project.events("dep")[0]["name"] == "shared"
        assert project.events("top")[0]["name"] == "shared"


FLOW_ZESTFILE = """
    from zest import needs, choose
    from zest_testing import record

    def fpga_flow():
        record("fpga_flow")
        return "fpga-result"

    def asic_flow():
        record("asic_flow")
        return "asic-result"

    def flow(impl=needs(choose("target", fpga=fpga_flow, asic=asic_flow))):
        record("flow", impl=impl)
"""


class TestChoose:
    """ "`target` becomes a parameter with the choices `fpga` and `asic`, and `--help` shows both
    branches." (`impl=needs(choose("target", fpga=fpga_flow, asic=asic_flow))`)"""

    def test_target_selects_the_first_branch(self, project):
        project.zestfile(FLOW_ZESTFILE)
        r = project.zest("flow", "target=fpga")
        assert r.ok, r
        assert project.events("flow")[0]["impl"] == "fpga-result"
        assert project.count("fpga_flow") == 1
        assert project.count("asic_flow") == 0

    def test_target_selects_the_other_branch(self, project):
        project.zestfile(FLOW_ZESTFILE)
        r = project.zest("flow", "target=asic")
        assert r.ok, r
        assert project.events("flow")[0]["impl"] == "asic-result"
        assert project.count("asic_flow") == 1
        assert project.count("fpga_flow") == 0

    def test_target_only_accepts_the_choices(self, project):
        project.zestfile(FLOW_ZESTFILE)
        r = project.zest("flow", "target=fpag")
        assert not r.ok, r
        assert project.count("flow") == 0
        assert project.count("fpga_flow") == 0 and project.count("asic_flow") == 0

    def test_help_shows_the_parameter_and_both_branches(self, project):
        # ASSUMPTION: "both branches" are shown by the names of the tasks they lead to.
        project.zestfile(FLOW_ZESTFILE)
        r = project.zest("flow", "--help")
        assert r.ok, r
        assert "target" in r.out
        assert "fpga" in r.out and "asic" in r.out
        assert "fpga_flow" in r.out and "asic_flow" in r.out

    def test_help_runs_nothing(self, project):
        project.zestfile(FLOW_ZESTFILE)
        r = project.zest("flow", "--help")
        assert r.ok, r
        assert "target" in r.out, "--help must have been shown"
        assert project.events() == []


class TestChooseDefault:
    """ "The parameter is required unless you give it a default: `choose("target", fpga=fpga_flow,
    asic=asic_flow, default="fpga")`." """

    WITH_DEFAULT = FLOW_ZESTFILE.replace("asic=asic_flow)", 'asic=asic_flow, default="fpga")')

    def test_required_without_a_default(self, project):
        project.zestfile(FLOW_ZESTFILE)
        r = project.zest("flow")
        assert not r.ok, r
        assert "target" in r.output
        assert project.count("flow") == 0
        assert project.count("fpga_flow") == 0 and project.count("asic_flow") == 0

    def test_default_is_used_when_not_given(self, project):
        assert "default=" in self.WITH_DEFAULT
        project.zestfile(self.WITH_DEFAULT)
        r = project.zest("flow")
        assert r.ok, r
        assert project.events("flow")[0]["impl"] == "fpga-result"
        assert project.count("asic_flow") == 0

    def test_default_can_be_overridden(self, project):
        project.zestfile(self.WITH_DEFAULT)
        r = project.zest("flow", "target=asic")
        assert r.ok, r
        assert project.events("flow")[0]["impl"] == "asic-result"
        assert project.count("fpga_flow") == 0


class TestDeclaredGraph:
    """ "The number of points in a fan-out can depend on results. Zest works it out before running
    anything when the values come from parameters, sources or cached tasks, and `--plan` shows it, e.g.
    `prove × 3`. When the values come from a task that has to run first, `--plan` shows the count as
    unknown: `prove × ?`." """

    ZESTFILE = """
        from zest import needs, each, source, Out
        from zest_testing import record

        def prove(prop: str):
            record("prove", prop=prop)
            return prop

        def uncached_props():
            record("uncached_props")
            return ["p1", "p2", "p3"]

        def cached_props(*, out: Out):
            record("cached_props")
            (out / "marker").write_text("x")
            return ["p1", "p2", "p3"]

        @source
        def source_props():
            return ["p1", "p2", "p3"]

        def from_task(runs=needs(prove, prop=each(uncached_props))):
            record("from_task")

        def from_cached(runs=needs(prove, prop=each(cached_props))):
            record("from_cached")

        def from_source(runs=needs(prove, prop=each(source_props))):
            record("from_source")

        def from_param(runs=needs(prove, prop=each(lambda n: [f"p{i}" for i in range(n)]))):
            record("from_param")
    """

    @staticmethod
    def _prove_line(r) -> str:
        lines = [line for line in r.out.splitlines() if "prove" in line]
        assert lines, r
        return lines[0]

    def test_count_is_unknown_when_values_come_from_a_task_that_must_run(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_task", "--plan")
        assert r.ok, r
        assert "prove × ?" in " ".join(self._prove_line(r).split())

    def test_plan_runs_nothing(self, project):
        project.zestfile(self.ZESTFILE)
        for args in (("from_task", "--plan"), ("from_param", "--plan", "n=2")):
            r = project.zest(*args)
            assert r.ok, r
            assert "prove" in r.out, "the plan must have been shown"
        assert project.events() == []

    def test_count_is_known_when_values_come_from_a_parameter(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_param", "--plan", "n=3")
        assert r.ok, r
        line = " ".join(self._prove_line(r).split())
        assert "prove × 3" in line
        assert "?" not in line

    def test_count_is_known_when_values_come_from_a_source(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_source", "--plan")
        assert r.ok, r
        line = " ".join(self._prove_line(r).split())
        assert "prove × 3" in line and "?" not in line

    def test_count_is_known_when_values_come_from_a_cached_task(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("cached_props").ok
        r = project.zest("from_cached", "--plan")
        assert r.ok, r
        line = " ".join(self._prove_line(r).split())
        assert "prove × 3" in line and "?" not in line

    def test_count_is_unknown_when_the_task_is_not_cached_yet(self, project):
        """A task that has to run first - here a cached task that has never run."""
        # ASSUMPTION: a cached task that hasn't run yet counts as "a task that has to run first".
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_cached", "--plan")
        assert r.ok, r
        assert "prove × ?" in " ".join(self._prove_line(r).split())

    def test_fan_out_over_a_task_result_runs(self, project):
        """The count that was unknown when planning is worked out once the task has run."""
        project.zestfile(self.ZESTFILE)
        r = project.zest("from_task")
        assert r.ok, r
        assert sorted(e["prop"] for e in project.events("prove")) == ["p1", "p2", "p3"]


class TestWhenADependencyFails:
    """ "A task that raises an error has no result, so nothing that depends on it runs. Zest reports
    tasks that couldn't run with the error. With `--keep-going`, independent tasks carry on, including
    the other points of a fan-out." """

    CHAIN = """
        from zest import needs, TaskFailed
        from zest_testing import record

        def broken():
            record("broken")
            raise TaskFailed("the-broken-reason")

        def middle(x=needs(broken)):
            record("middle")

        def final(y=needs(middle)):
            record("final")

        def independent():
            record("independent")
    """

    def test_dependants_do_not_run(self, project):
        project.zestfile(self.CHAIN)
        r = project.zest("final")
        assert not r.ok, r
        assert project.count("broken") == 1
        assert project.count("middle") == 0
        assert project.count("final") == 0

    def test_report_names_the_unrunnable_tasks_with_the_error(self, project):
        project.zestfile(self.CHAIN)
        r = project.zest("final")
        assert not r.ok, r
        assert "the-broken-reason" in r.output
        assert "broken" in r.output
        assert "middle" in r.output and "final" in r.output

    def test_failing_dependency_fails_the_run_even_with_independent_work(self, project):
        project.zestfile(self.CHAIN)
        r = project.zest("final", "independent", "--keep-going")
        assert not r.ok, r

    def test_keep_going_runs_independent_tasks(self, project):
        project.zestfile(self.CHAIN)
        r = project.zest("final", "independent", "--keep-going")
        assert not r.ok, r
        assert project.count("independent") == 1
        assert project.count("middle") == 0 and project.count("final") == 0

    def test_keep_going_short_flag(self, project):
        project.zestfile(self.CHAIN)
        r = project.zest("final", "independent", "-k")
        assert not r.ok, r
        assert project.count("independent") == 1

    def test_keep_going_still_skips_dependants(self, project):
        project.zestfile(self.CHAIN)
        r = project.zest("final", "--keep-going")
        assert not r.ok, r
        assert "the-broken-reason" in r.output
        assert project.count("middle") == 0

    FANOUT = """
        from zest import needs, each, TaskFailed
        from zest_testing import record

        def sim(seed: int):
            record("sim", seed=seed)
            if seed == 2:
                raise TaskFailed("seed-2-failed")
            return seed

        def regress(runs=needs(sim, seed=each(range(5)))):
            record("regress")
    """

    def test_keep_going_runs_the_other_points_of_a_fan_out(self, project):
        project.zestfile(self.FANOUT)
        r = project.zest("regress", "--keep-going")
        assert not r.ok, r
        assert sorted(e["seed"] for e in project.events("sim")) == [0, 1, 2, 3, 4]
        assert "seed-2-failed" in r.output

    def test_failed_point_means_the_summary_does_not_run(self, project):
        project.zestfile(self.FANOUT)
        r = project.zest("regress", "--keep-going")
        assert not r.ok, r
        assert project.count("regress") == 0
        assert "regress" in r.output

    def test_failed_point_is_not_cached_but_the_others_are(self, project):
        """Each point is cached on its own; a task that raised has no result to restore."""
        # ASSUMPTION: points that succeeded are cached even when a sibling failed (they produce no files,
        # so they are marked `@cached`).
        project.zestfile("""
            from zest import needs, each, TaskFailed, cached
            from zest_testing import record

            @cached
            def sim(seed: int):
                record("sim", seed=seed)
                if seed == 2:
                    raise TaskFailed("seed-2-failed")
                return seed

            def regress(runs=needs(sim, seed=each(range(5)))):
                record("regress")
        """)
        assert not project.zest("regress", "--keep-going").ok
        project.clear_events()
        assert not project.zest("regress", "--keep-going").ok
        assert [e["seed"] for e in project.events("sim")] == [2]
