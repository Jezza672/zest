"""Integration tests for docs/Zestfiles.md, section `## Fanning out`.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import re

SIM = """
    from collections.abc import Mapping
    from zest import needs, each
    from zest_testing import record, barrier

    def sim(seed: int, config: str = "small"):
        record("sim", seed=seed, config=config)
        return {"seed": seed, "config": config, "value": seed * 10}
"""


def with_summary(summary: str) -> str:
    return SIM + summary


class TestMapping:
    """ "`each(...)` runs a dependency once for each value ... The parameter receives a mapping from
    values to results" """

    ZESTFILE = with_summary('''
    def regress(runs=needs(sim, seed=each(range(4)))):
        """Run 4 seeds and summarise them."""
        failed = [key.seed for key, result in runs.items() if result["value"] > 15]
        record("regress", is_mapping=isinstance(runs, Mapping), n=len(runs), failed=failed)
''')

    def test_runs_the_dependency_once_per_value(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("regress")
        assert r.ok, r
        assert sorted(e["seed"] for e in project.events("sim")) == [0, 1, 2, 3]

    def test_parameter_is_a_mapping_with_one_entry_per_value(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("regress").ok
        event = project.events("regress")[0]
        assert event["is_mapping"] is True and event["n"] == 4

    def test_items_pair_keys_with_results(self, project):
        """The guide's `key.seed for key, result in runs.items()`."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("regress").ok
        assert sorted(project.events("regress")[0]["failed"]) == [2, 3]


class TestKeysAndLookup:
    """ "Keys are named tuples of the swept parameters, so `key.seed` works. With one swept parameter you
    can look a result up by its value, `runs[3]`. With several, use a tuple in the order they're
    declared: `runs[3, "small"]`. `runs.values()` gives the results in sweep order." """

    def test_keys_are_named_tuples(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each([5, 1, 3]))):
        keys = list(runs)
        record("regress", fields=list(keys[0]._fields), is_tuple=isinstance(keys[0], tuple),
               seeds=[key.seed for key in keys])
""")
        )
        assert project.zest("regress").ok
        event = project.events("regress")[0]
        assert event["fields"] == ["seed"] and event["is_tuple"] is True
        assert sorted(event["seeds"]) == [1, 3, 5]

    def test_key_attributes_for_several_swept_parameters(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(range(2)), config=each(["small", "large"]))):
        keys = list(runs)
        record("regress", fields=list(keys[0]._fields),
               pairs=sorted([key.seed, key.config] for key in keys))
""")
        )
        assert project.zest("regress").ok
        event = project.events("regress")[0]
        assert event["fields"] == ["seed", "config"]
        assert event["pairs"] == [[0, "large"], [0, "small"], [1, "large"], [1, "small"]]

    def test_lookup_by_value_with_one_swept_parameter(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(range(5)))):
        record("regress", three=runs[3]["value"], zero=runs[0]["value"])
""")
        )
        assert project.zest("regress").ok
        event = project.events("regress")[0]
        assert event["three"] == 30 and event["zero"] == 0

    def test_lookup_by_tuple_with_several_swept_parameters(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(range(5)), config=each(["small", "large"]))):
        record("regress", a=runs[3, "small"]["value"], b=runs[3, "large"]["config"])
""")
        )
        assert project.zest("regress").ok
        event = project.events("regress")[0]
        assert event["a"] == 30 and event["b"] == "large"

    def test_tuple_order_is_the_order_declared(self, project):
        """The order is that of the `each` arguments in `needs(...)`, not alphabetical."""
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, config=each(["small", "large"]), seed=each(range(3)))):
        record("regress", got=runs["large", 2]["value"])
""")
        )
        assert project.zest("regress").ok
        assert project.events("regress")[0]["got"] == 20

    def test_values_are_in_sweep_order(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each([4, 2, 9, 0]))):
        record("regress", values=[r["seed"] for r in runs.values()])
""")
        )
        assert project.zest("regress").ok
        assert project.events("regress")[0]["values"] == [4, 2, 9, 0]


class TestCombinations:
    """ "Several `each` values give every combination: `needs(sim, seed=each(range(10)),
    config=each(configs))`." """

    ZESTFILE = with_summary("""
    configs = ["small", "medium", "large"]

    def regress(runs=needs(sim, seed=each(range(4)), config=each(configs))):
        record("regress", n=len(runs), keys=sorted([k.seed, k.config] for k in runs))
""")

    def test_every_combination_runs(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("regress")
        assert r.ok, r
        ran = sorted((e["seed"], e["config"]) for e in project.events("sim"))
        assert ran == sorted((s, c) for s in range(4) for c in ["small", "medium", "large"])

    def test_mapping_has_every_combination(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("regress").ok
        event = project.events("regress")[0]
        assert event["n"] == 12
        assert len(event["keys"]) == 12


class TestEachArguments:
    """ "`each` accepts any of these: a list or other iterable; a source or task whose result is
    iterable, e.g. `each(properties)`; a function of parameters, e.g. `each(lambda n: range(n))`, where
    `n` becomes a parameter of the task." """

    def test_list(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each([7, 8, 9]))):
        record("regress", seeds=sorted(k.seed for k in runs))
""")
        )
        assert project.zest("regress").ok
        assert project.events("regress")[0]["seeds"] == [7, 8, 9]

    def test_other_iterables(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(range(2)), config=each(("a", "b")))):
        record("regress", n=len(runs))

    def regress_gen(runs=needs(sim, seed=each(x * 2 for x in range(3)))):
        record("regress_gen", seeds=sorted(k.seed for k in runs))
""")
        )
        assert project.zest("regress", "regress_gen").ok
        assert project.events("regress")[0]["n"] == 4
        assert project.events("regress_gen")[0]["seeds"] == [0, 2, 4]

    def test_task_with_an_iterable_result(self, project):
        project.zestfile(
            with_summary("""
    def properties():
        record("properties")
        return [11, 12, 13]

    def regress(runs=needs(sim, seed=each(properties))):
        record("regress", seeds=sorted(k.seed for k in runs))
""")
        )
        r = project.zest("regress")
        assert r.ok, r
        assert project.count("properties") == 1
        assert project.events("regress")[0]["seeds"] == [11, 12, 13]

    def test_source_with_an_iterable_result(self, project):
        project.zestfile(
            with_summary("""
    from zest import source

    @source
    def properties():
        return [21, 22]

    def regress(runs=needs(sim, seed=each(properties))):
        record("regress", seeds=sorted(k.seed for k in runs))
""")
        )
        r = project.zest("regress")
        assert r.ok, r
        assert project.events("regress")[0]["seeds"] == [21, 22]

    def test_function_of_parameters(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(lambda n: range(n)))):
        record("regress", seeds=sorted(k.seed for k in runs))
""")
        )
        r = project.zest("regress", "n=3")
        assert r.ok, r
        assert project.events("regress")[0]["seeds"] == [0, 1, 2]

    def test_function_of_parameters_follows_the_command_line(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(lambda n: range(n)))):
        record("regress", seeds=sorted(k.seed for k in runs))
""")
        )
        assert project.zest("regress", "n=2").ok
        assert project.events("regress")[0]["seeds"] == [0, 1]

    def test_parameter_of_the_function_becomes_a_parameter_of_the_task(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(lambda n: range(n)))):
        pass
""")
        )
        assert project.zest("regress", "n=1").ok
        r = project.zest("regress", "nn=1")
        assert not r.ok, r
        helped = project.zest("regress", "--help")
        assert helped.ok, helped
        assert re.search(r"(?<![\w-])n(?![\w-])", helped.out), helped.out

    def test_missing_function_parameter_is_an_error(self, project):
        # ASSUMPTION: `n` has no default, so it is a required parameter; leaving it out is an error.
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(lambda n: range(n)))):
        record("regress")
""")
        )
        r = project.zest("regress")
        assert not r.ok, r
        assert project.count("regress") == 0


class TestPointsAreIndependent:
    """ "Each point is a separate run of the dependency, cached on its own and run in parallel with the
    others." """

    def test_each_point_is_a_separate_run(self, project):
        project.zestfile(
            with_summary("""
    def regress(runs=needs(sim, seed=each(range(3)))):
        record("regress")
""")
        )
        assert project.zest("regress").ok
        assert project.count("sim") == 3
        assert len({e["pid"] for e in project.events("sim")}) >= 1

    def test_each_point_is_cached_on_its_own(self, project):
        # `sim` produces no files, so it is only cached when marked `@cached`.
        project.zestfile(
            SIM.replace("    def sim", "    @cached\n    def sim").replace(
                "from zest import needs, each", "from zest import needs, each, cached"
            )
            + """
    def regress(runs=needs(sim, seed=each(lambda n: range(n)))):
        record("regress", n=len(runs))
"""
        )
        assert project.zest("regress", "n=3").ok
        assert project.count("sim") == 3
        project.clear_events()
        r = project.zest("regress", "n=5")
        assert r.ok, r
        assert sorted(e["seed"] for e in project.events("sim")) == [3, 4]
        assert project.events("regress")[0]["n"] == 5

    def test_points_run_in_parallel(self, project):
        # The barrier only opens if all three points are running at the same time.
        project.zestfile(
            SIM.replace(
                'record("sim", seed=seed, config=config)',
                'record("sim", seed=seed, config=config)\n        barrier("points", 3)',
            )
            + """
    def regress(runs=needs(sim, seed=each(range(3)))):
        record("regress", n=len(runs))
"""
        )
        r = project.zest("regress", "-j", "8", timeout=60)
        assert r.ok, r
        assert project.count("regress") == 1


SELF_SWEEP = """
    from collections.abc import Mapping
    from zest import needs, each
    from zest_testing import record

    def sim(seed: int = each(range(4))):
        record("sim", seed=seed)
        return seed * 10

    def fixed_in_needs(r=needs(sim, seed=3)):
        record("fixed_in_needs", is_mapping=isinstance(r, Mapping), r=r if not isinstance(r, Mapping) else None)

    def own_parameter(seed: int = 2, r=needs(sim)):
        record("own_parameter", is_mapping=isinstance(r, Mapping), r=r if not isinstance(r, Mapping) else None)

    def unfixed(r=needs(sim)):
        record("unfixed", is_mapping=isinstance(r, Mapping),
               keys=sorted(k.seed for k in r) if isinstance(r, Mapping) else None,
               values=sorted(r.values()) if isinstance(r, Mapping) else None)
"""


class TestSweepingOwnParameter:
    """ "A task can also sweep one of its own parameters by default: def sim(seed: int =
    each(range(100)), *, out: Out) ... `zest sim` runs all 100 seeds, and `zest sim seed=3` runs
    one." """

    def test_runs_every_seed_by_default(self, project):
        project.zestfile(SELF_SWEEP)
        r = project.zest("sim")
        assert r.ok, r
        assert sorted(e["seed"] for e in project.events("sim")) == [0, 1, 2, 3]

    def test_seed_on_the_command_line_runs_one(self, project):
        project.zestfile(SELF_SWEEP)
        r = project.zest("sim", "seed=3")
        assert r.ok, r
        assert [e["seed"] for e in project.events("sim")] == [3]

    def test_the_default_sweep_is_cached_per_point(self, project):
        project.zestfile("""
            from zest import each, Out
            from zest_testing import record

            def sim(seed: int = each(range(4)), *, out: Out):
                record("sim", seed=seed)
                (out / "r.txt").write_text(str(seed))
                return seed
        """)
        assert project.zest("sim").ok
        assert project.count("sim") == 4
        project.clear_events()
        assert project.zest("sim").ok
        assert project.count("sim") == 0
        assert project.zest("sim", "seed=2").ok
        assert project.count("sim") == 0


class TestResultShape:
    """ "A task that depends on `sim` receives a single result if it fixes `seed`, either in
    `needs(sim, seed=3)` or by having a `seed` parameter of its own. Otherwise it receives a mapping. It
    still receives a mapping, with one entry, when `seed=3` is given on the command line, so its code
    doesn't have to handle two shapes." """

    def test_single_result_when_fixed_in_needs(self, project):
        project.zestfile(SELF_SWEEP)
        r = project.zest("fixed_in_needs")
        assert r.ok, r
        event = project.events("fixed_in_needs")[0]
        assert event["is_mapping"] is False and event["r"] == 30
        assert [e["seed"] for e in project.events("sim")] == [3]

    def test_single_result_with_a_seed_parameter_of_its_own(self, project):
        project.zestfile(SELF_SWEEP)
        r = project.zest("own_parameter")
        assert r.ok, r
        event = project.events("own_parameter")[0]
        assert event["is_mapping"] is False and event["r"] == 20
        assert [e["seed"] for e in project.events("sim")] == [2]

    def test_own_seed_parameter_follows_the_command_line(self, project):
        project.zestfile(SELF_SWEEP)
        assert project.zest("own_parameter", "seed=1").ok
        assert project.events("own_parameter")[0]["r"] == 10

    def test_mapping_otherwise(self, project):
        project.zestfile(SELF_SWEEP)
        r = project.zest("unfixed")
        assert r.ok, r
        event = project.events("unfixed")[0]
        assert event["is_mapping"] is True
        assert event["keys"] == [0, 1, 2, 3]
        assert event["values"] == [0, 10, 20, 30]

    def test_still_a_mapping_with_one_entry_when_narrowed_on_the_command_line(self, project):
        project.zestfile(SELF_SWEEP)
        r = project.zest("unfixed", "seed=3")
        assert r.ok, r
        event = project.events("unfixed")[0]
        assert event["is_mapping"] is True
        assert event["keys"] == [3]
        assert event["values"] == [30]
        assert [e["seed"] for e in project.events("sim")] == [3]
