"""`@uses` and `pools`, what a run uses, and the accounting that decides where it can start."""

import sys
import textwrap

import pytest

from zest.core import ir
from zest.core.encoding import encode
from zest.core.errors import CheckError, UsageError
from zest.core.expand import Expander
from zest.core.resources import (
    CPUS,
    Capacity,
    Demand,
    Offer,
    PoolLimits,
    exceeds_executors,
    exceeds_pool,
)
from zest.exec.resources import Budget
from zest.frontend import declarations as decl
from zest.frontend import importhook, loader, lower
from zest.frontend.callbacks import Callbacks
from zest.frontend.settings import Settings
from zest.session.demands import Demands, describe
from zest.session.graphing import Growth
from zest.session.loading import Project, Zestfiles

# pool limits ---------------------------------------------------------------------------------------------


def test_a_pool_limit_comes_from_the_zestfile_that_declares_it():
    limits = PoolLimits({"/cpu": {"licence": 6}, "/gpu": {"licence": 4}}, {})
    assert limits.limit("/cpu", "licence") == 6
    assert limits.limit("/gpu", "licence") == 4


def test_a_zestfile_that_declares_nothing_takes_the_limit_from_the_one_that_includes_it():
    limits = PoolLimits({"/root": {"licence": 2}}, {"/lib": "/root"})
    assert limits.limit("/lib", "licence") == 2


def test_the_nearest_declaring_zestfile_in_the_chain_of_includes_wins():
    limits = PoolLimits({"/root": {"licence": 2}, "/mid": {"licence": 3}}, {"/leaf": "/mid", "/mid": "/root"})
    assert limits.limit("/leaf", "licence") == 3
    assert limits.limit("/mid", "licence") == 3


def test_an_included_zestfile_that_declares_a_pool_keeps_its_own_limit():
    limits = PoolLimits({"/root": {"licence": 2}, "/lib": {"licence": 9}}, {"/lib": "/root"})
    assert limits.limit("/lib", "licence") == 9


def test_an_included_zestfile_keeps_its_own_limit_whichever_zestfile_includes_it():
    declared = {"/a": {"licence": 2}, "/b": {"licence": 4}, "/lib": {"licence": 3}}
    assert PoolLimits(declared, {"/lib": "/a"}).limit("/lib", "licence") == 3
    assert PoolLimits(declared, {"/lib": "/b"}).limit("/lib", "licence") == 3


def test_a_name_no_zestfile_declares_is_no_pool():
    limits = PoolLimits({"/root": {"licence": 2}}, {"/lib": "/root"})
    assert limits.limit("/lib", "mem_gb") is None
    assert limits.limits_for("/lib", {"cpus": 1, "licence": 1, "mem_gb": 8}) == {"licence": 2}


# the check for what nothing can give -------------------------------------------------------------------


def test_a_run_over_its_pool_is_found():
    found = exceeds_pool(Demand({"cpus": 1, "licence": 5}, {"licence": 4}))
    assert found is not None and (found.resource, found.amount, found.limit, found.holder) == (
        "licence",
        5,
        4,
        "pool",
    )
    assert exceeds_pool(Demand({"cpus": 1, "licence": 4}, {"licence": 4})) is None


def test_a_resource_every_executor_limits_below_the_amount_is_found():
    offers = [Offer("local", Capacity({"cpus": 4, "gpu": 0}))]
    found = exceeds_executors(Demand({"cpus": 1, "gpu": 1}, {}), offers)
    assert found is not None and (found.resource, found.limit, found.holder) == ("gpu", 0, "local")


def test_a_resource_that_one_executor_can_give_is_not_found():
    offers = [Offer("local", Capacity({"gpu": 0})), Offer("farm", Capacity({"gpu": 8}))]
    assert exceeds_executors(Demand({"cpus": 1, "gpu": 1}, {}), offers) is None


def test_a_resource_an_executor_doesnt_list_is_unlimited_on_it():
    offers = [Offer("local", Capacity({"gpu": 0})), Offer("farm", Capacity({}))]
    assert exceeds_executors(Demand({"cpus": 1, "gpu": 100}, {}), offers) is None


def test_more_cpus_than_every_executor_has_is_not_found_because_it_runs_alone():
    offers = [Offer("local", Capacity({"cpus": 2}))]
    assert exceeds_executors(Demand({"cpus": 64}, {}), offers) is None


def test_the_message_names_the_run_the_resource_and_what_to_change():
    offers = [Offer("local", Capacity({"gpu": 0}))]
    unmet = exceeds_executors(Demand({"cpus": 1, "gpu": 1}, {}), offers)
    assert unmet is not None
    text = describe(unmet, "train (seed=1)")
    assert "train (seed=1)" in text and "gpu" in text and "local-resources" in text
    pool = exceeds_pool(Demand({"cpus": 1, "licence_a": 5}, {"licence_a": 4}))
    assert pool is not None
    assert "licence_a" in describe(pool, "greedy") and "pools(" in describe(pool, "greedy")


# the budget ----------------------------------------------------------------------------------------------


def test_a_budget_places_a_run_on_the_first_executor_with_room_and_gives_the_room_back():
    budget = Budget([Capacity({"cpus": 1}), Capacity({"cpus": 1})])
    demand = Demand({"cpus": 1}, {})
    first = budget.place(demand)
    assert first == 0
    charge = budget.take(0, demand)
    assert budget.place(demand) == 1
    budget.give_back(charge)
    assert budget.place(demand) == 0


def test_a_run_that_uses_more_cpus_than_the_executor_has_takes_all_of_them():
    budget = Budget([Capacity({"cpus": 4})])
    big = Demand({"cpus": 9}, {})
    assert budget.too_large(big)
    charge = budget.take(0, big)
    assert charge.amounts[CPUS] == 4
    assert budget.place(Demand({"cpus": 1}, {})) is None
    budget.give_back(charge)
    assert budget.place(Demand({"cpus": 1}, {})) == 0


def test_a_large_run_has_room_only_where_nothing_runs():
    budget = Budget([Capacity({"cpus": 2})])
    budget.take(0, Demand({"cpus": 1}, {}))
    assert budget.place(Demand({"cpus": 3}, {})) is None


def test_the_first_executor_takes_no_other_run_while_a_large_run_waits():
    budget = Budget([Capacity({"cpus": 4}), Capacity({"cpus": 4})])
    small = Demand({"cpus": 1}, {})
    assert budget.place(small, large_waiting=True) == 1


def test_a_run_over_the_cpus_of_one_executor_is_not_too_large_when_another_has_enough():
    budget = Budget([Capacity({"cpus": 2}), Capacity({"cpus": 8})])
    assert not budget.too_large(Demand({"cpus": 6}, {}))
    assert budget.place(Demand({"cpus": 6}, {})) == 1


def test_a_resource_the_executor_doesnt_list_is_not_counted_against_it():
    budget = Budget([Capacity({"cpus": 4})])
    demand = Demand({"cpus": 1, "mem_gb": 1000}, {})
    budget.take(0, demand)
    assert budget.place(demand) == 0


def test_a_pool_is_counted_across_executors():
    budget = Budget([Capacity({"cpus": 4}), Capacity({"cpus": 4})])
    demand = Demand({"cpus": 1, "licence": 1}, {"licence": 1})
    assert budget.place(demand) == 0
    charge = budget.take(0, demand)
    assert budget.place(demand) is None
    budget.give_back(charge)
    assert budget.place(demand) == 0


# @uses and pools declarations --------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    saved = list(sys.path)
    yield root
    sys.path[:] = saved
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def load(project, source):
    path = project / "Zestfile.py"
    path.write_text(textwrap.dedent(source))
    callbacks = Callbacks(str(project))
    loaded = loader.load(str(project), str(path))
    lowered = lower.lower(loaded, callbacks, str(project))
    return loaded, lowered, callbacks


def test_uses_records_amounts_and_lowers_them_to_specs(project):
    _, lowered, _ = load(
        project,
        """
        from zest import uses

        @uses(cpus=4, mem_gb=32)
        def big(): pass

        def plain(): pass
        """,
    )
    assert lowered.public["big"].uses == (ir.Use("cpus", 4), ir.Use("mem_gb", 32))
    assert lowered.public["plain"].uses == ()


def test_a_later_use_of_the_decorator_replaces_the_amount_of_a_name_and_adds_the_others(project):
    _, lowered, _ = load(
        project,
        """
        from zest import uses

        @uses(licence=1)
        @uses(cpus=2, licence=3)
        def t(): pass
        """,
    )
    assert {u.name: u.amount for u in lowered.public["t"].uses} == {"cpus": 2, "licence": 1}


def test_an_amount_that_is_a_function_names_the_parameters_it_takes(project):
    _, lowered, _ = load(
        project,
        """
        from zest import uses

        @uses(cpus=lambda jobs: jobs)
        def synth(jobs: int = 8): pass
        """,
    )
    (use,) = lowered.public["synth"].uses
    assert use.name == "cpus" and use.callback is not None and use.args == ("jobs",)


def test_a_bound_alias_keeps_the_amounts_of_its_task(project):
    _, lowered, _ = load(
        project,
        """
        from zest import uses

        @uses(cpus=3)
        def t(width: int = 1): pass

        small = t.bind(width=2)
        """,
    )
    assert lowered.public["small"].uses == (ir.Use("cpus", 3),)


@pytest.mark.parametrize("amount", ["1", 1.5, True, None])
def test_uses_refuses_an_amount_that_isnt_a_whole_number_or_a_function(amount):
    with pytest.raises(TypeError, match="whole number"):
        decl.uses(cpus=amount)


def test_uses_refuses_a_negative_amount():
    with pytest.raises(ValueError, match="at least 0"):
        decl.uses(cpus=-1)


def test_pools_are_collected_for_the_zestfile_that_declares_them(project):
    loaded, _, _ = load(
        project,
        """
        from zest import pools

        pools(licence_a=4)
        pools(licence_b=1, licence_a=2)

        def t(): pass
        """,
    )
    assert loaded.pools == {"licence_a": 2, "licence_b": 1}


def test_a_zestfile_without_pools_has_none(project):
    loaded, _, _ = load(project, "def t(): pass\n")
    assert loaded.pools == {}


@pytest.mark.parametrize("limit", ["4", 2.5, True])
def test_pools_refuses_a_limit_that_isnt_a_whole_number(limit):
    with pytest.raises(TypeError, match="whole number"):
        decl.pools(licence=limit)


def test_pools_refuses_a_negative_limit():
    with pytest.raises(ValueError, match="at least 0"):
        decl.pools(licence=-1)


def test_pools_called_outside_a_zestfile_says_where_to_call_it():
    with pytest.raises(UsageError, match="top level of a Zestfile"):
        decl.pools(licence=1)


# what each run uses -------------------------------------------------------------------------------------


def _zestfiles(project, source):
    loaded, lowered, callbacks = load(project, source)
    path = loaded.path
    files = {path: loaded}
    return Zestfiles(
        Project(str(project), path, str(project)),
        callbacks,
        files,
        {path: lowered.public},
        lowered.linked,
        Settings(str(project), {}, {}),
    )


def _graph(zestfiles, *names):
    expander = Expander(zestfiles.specs, {}, zestfiles.callbacks)
    return expander([zestfiles.public[zestfiles.project.zestfile][n].table_key for n in names])


def test_a_run_uses_one_cpu_unless_its_task_says_otherwise(project):
    zestfiles = _zestfiles(project, "def t(): pass\n")
    graph = _graph(zestfiles, "t")
    demand = Demands(zestfiles, graph).of(graph.requested[0])
    assert demand.amounts == {CPUS: 1} and demand.pools == {}


def test_a_run_uses_the_amounts_its_task_declares_and_the_limits_of_its_pools(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import pools, uses

        pools(licence=4)

        @uses(cpus=2, licence=1, mem_gb=8)
        def t(): pass
        """,
    )
    graph = _graph(zestfiles, "t")
    demand = Demands(zestfiles, graph).of(graph.requested[0])
    assert demand.amounts == {CPUS: 2, "licence": 1, "mem_gb": 8}
    assert demand.pools == {"licence": 4}


def test_an_amount_that_is_a_function_is_worked_out_from_the_parameters_of_each_run(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import each, uses

        @uses(cpus=lambda jobs: jobs)
        def synth(top: str = each(["a", "b"]), jobs: int = 3): pass
        """,
    )
    graph = _graph(zestfiles, "synth")
    demands = Demands(zestfiles, graph)
    assert [demands.of(r).cpus for r in graph.requested] == [3, 3]


def test_a_function_that_fails_is_an_error_naming_the_task_and_the_resource(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import uses

        @uses(cpus=lambda: 1 / 0)
        def t(): pass
        """,
    )
    graph = _graph(zestfiles, "t")
    with pytest.raises(UsageError, match=r"`t` can't work out how much `cpus`.*ZeroDivisionError"):
        Demands(zestfiles, graph).of(graph.requested[0])


def test_a_function_that_returns_something_else_than_a_whole_number_is_an_error(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import uses

        @uses(cpus=lambda: "many")
        def t(): pass
        """,
    )
    graph = _graph(zestfiles, "t")
    with pytest.raises(UsageError, match="whole number"):
        Demands(zestfiles, graph).of(graph.requested[0])


def test_the_check_names_a_run_that_nothing_can_give_the_resource_for(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import uses

        @uses(gpu=1)
        def train(): pass
        """,
    )
    graph = _graph(zestfiles, "train")
    growth = Growth(zestfiles, graph, [Offer("local", Capacity({"cpus": 4, "gpu": 0}))])
    with pytest.raises(CheckError, match=r"train.*gpu"):
        growth.check_graph({})


def test_the_check_names_a_run_over_its_pool(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import pools, uses

        pools(licence_a=4)

        @uses(licence_a=5)
        def greedy(): pass
        """,
    )
    graph = _graph(zestfiles, "greedy")
    growth = Growth(zestfiles, graph, [Offer("local", Capacity({"cpus": 4}))])
    with pytest.raises(CheckError, match=r"greedy.*licence_a"):
        growth.check_graph({})


def test_runs_that_fit_pass_the_check_and_no_offers_means_no_check(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import uses

        @uses(gpu=1, cpus=64)
        def t(): pass
        """,
    )
    graph = _graph(zestfiles, "t")
    Growth(zestfiles, graph, [Offer("local", Capacity({"cpus": 4}))]).check_graph({})
    Growth(zestfiles, graph).check_graph({})


def _fanned_out(project, source):
    """Build the graph of `regress`, expand its fan-out over two seeds, and return the growth and added runs."""
    zestfiles = _zestfiles(project, source)
    expander = Expander(zestfiles.specs, {}, zestfiles.callbacks)
    graph = expander([zestfiles.public[zestfiles.project.zestfile]["regress"].table_key])
    [node] = graph.deferred.values()
    delta = expander.deferred(graph, node.id, {"seed": [encode(1), encode(2)]})
    growth = Growth(zestfiles, graph, [Offer("local", Capacity({"cpus": 4}))])
    return growth, [r.id for r in delta.runs]


def test_the_check_of_runs_a_fan_out_adds_names_the_task_and_pool_they_exceed(project):
    growth, added = _fanned_out(
        project,
        """
        from zest import each, needs, pools, uses

        pools(licence=1)

        def properties(): return [1, 2]

        @uses(licence=2)
        def sim(seed: int = 0): pass

        def regress(runs=needs(sim, seed=each(properties))): pass
        """,
    )
    problem = growth.check_added(added)
    assert problem is not None and "sim" in problem and "`licence`" in problem


def test_the_check_of_runs_a_fan_out_adds_reports_an_amount_function_that_fails(project):
    growth, added = _fanned_out(
        project,
        """
        from zest import each, needs, uses

        def properties(): return [1, 2]

        @uses(cpus=lambda seed: 1 // 0)
        def sim(seed: int = 0): pass

        def regress(runs=needs(sim, seed=each(properties))): pass
        """,
    )
    problem = growth.check_added(added)
    assert problem is not None and "`sim` can't work out how much `cpus` it uses" in problem


def test_the_check_of_runs_a_fan_out_adds_passes_runs_that_fit(project):
    growth, added = _fanned_out(
        project,
        """
        from zest import each, needs, pools, uses

        pools(licence=2)

        def properties(): return [1, 2]

        @uses(licence=2)
        def sim(seed: int = 0): pass

        def regress(runs=needs(sim, seed=each(properties))): pass
        """,
    )
    assert growth.check_added(added) is None


def test_a_run_is_interactive_when_its_task_is_or_an_interactive_value_of_it_is_true(project):
    zestfiles = _zestfiles(
        project,
        """
        from zest import Interactive, interactive

        @interactive
        def flagged(): pass

        def plain(): pass

        def asked(ui: Interactive = True): pass

        def not_asked(ui: Interactive = False): pass
        """,
    )
    graph = _graph(zestfiles, "flagged", "plain", "asked", "not_asked")
    demands = Demands(zestfiles, graph)
    found = {zestfiles.specs[graph.runs[r].task].name: demands.interactive(r) for r in graph.requested}
    assert found == {"flagged": True, "plain": False, "asked": True, "not_asked": False}


def test_a_run_that_is_interactive_needs_the_terminal(project):
    zestfiles = _zestfile_of_two_tasks(project)
    graph = _graph(zestfiles, "flagged", "plain")
    demands = Demands(zestfiles, graph)
    found = {zestfiles.specs[graph.runs[r].task].name: demands.of(r).terminal for r in graph.requested}
    assert found == {"flagged": True, "plain": False}


def _zestfile_of_two_tasks(project):
    return _zestfiles(
        project,
        """
        from zest import interactive

        @interactive
        def flagged(): pass

        def plain(): pass
        """,
    )
