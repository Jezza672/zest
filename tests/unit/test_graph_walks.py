"""The walks over a graph of runs: consumers, chains to the requested runs, closures, linked parameters, sources
and pending runs (wiki Architecture §4)."""

from zest.core import ir
from zest.core.encoding import encode
from zest.core.expand import Expander
from zest.core.ir import Each, Link, ParamSlot, TaskSpec


def spec(name, params=(), links=(), kind=ir.Kind.TASK):
    return TaskSpec(
        id=ir.task_id(name), full_path=name, locator=ir.Locator("/z/Zestfile.py", "m", name), kind=kind,
        flags=ir.Flag(0), name=name, params=tuple(params), links=tuple(links),
    )  # fmt: skip


def needs(name):
    return ParamSlot(name, ir.Role.NEEDS, "", None, True, False)


def value(name, default=None):
    return ParamSlot(name, ir.Role.VALUE, "", None if default is None else encode(default))


class Ask:
    def convert(self, task, name, raw):
        return encode(raw)

    def each(self, callback, assignment):
        return [encode(v) for v in range(2)]


def built(specs, requested):
    table = {s.id: s for s in specs}
    graph = Expander(table, {}, Ask())([ir.task_id(r) for r in requested])
    by_name = {table[run.task].name: run_id for run_id, run in graph.runs.items()}
    return graph, table, by_name


def built_with_expander(specs, requested):
    table = {s.id: s for s in specs}
    expander = Expander(table, {}, Ask())
    graph = expander([ir.task_id(r) for r in requested])
    by_name = {table[run.task].name: run_id for run_id, run in graph.runs.items()}
    return expander, graph, table, by_name


def fan_out_specs():
    props = spec("props", kind=ir.Kind.SOURCE)
    prove = spec("prove", [value("prop")])
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    return [props, prove, spec("deferred", [needs("r")], [link], kind=ir.Kind.SOURCE)]


def chain_specs():
    return [
        spec("broken", [value("x", 1)]),
        spec("middle", [needs("a")], [Link("a", ir.task_id("broken"), fixed=(("x", encode(2)),))]),
        spec("final", [needs("b")], [Link("b", ir.task_id("middle"))]),
        spec("other", [needs("c")], [Link("c", ir.task_id("broken"), fixed=(("x", encode(2)),))]),
    ]


def test_consumers_lists_the_runs_that_use_each_result_and_follows_the_graph_as_it_grows():
    graph, _, ids = built(chain_specs(), ["final"])
    assert graph.consumers() == {ids["broken"]: [ids["middle"]], ids["middle"]: [ids["final"]]}
    assert graph.consumers() is graph.consumers()


def test_the_consumers_follow_the_runs_a_fan_out_adds_to_the_graph():
    expander, graph, _, ids = built_with_expander(fan_out_specs(), ["deferred"])
    assert graph.consumers() == {}
    [node] = graph.deferred.values()
    delta = expander.deferred(graph, node.id, {"prop": [encode("p1"), encode("p2")]})
    added = [r.id for r in delta.runs]
    assert len(added) == 2
    assert graph.consumers() == {run_id: [ids["deferred"]] for run_id in added}


def test_a_chain_runs_from_each_requested_run_that_needs_a_run_down_to_it():
    graph, _, ids = built(chain_specs(), ["final", "other"])
    assert graph.chains(ids["broken"]) == [
        [ids["final"], ids["middle"], ids["broken"]],
        [ids["other"], ids["broken"]],
    ]


def test_a_run_no_requested_run_needs_is_a_chain_of_its_own():
    graph, _, ids = built(chain_specs(), ["final"])
    assert graph.chains("elsewhere") == [["elsewhere"]]
    assert graph.chains(ids["final"]) == [[ids["final"]]]


def test_a_closure_holds_a_run_and_everything_it_waits_for_nearest_first_each_once():
    graph, _, ids = built(chain_specs(), ["final"])
    assert graph.closure(ids["final"]) == [ids["final"], ids["middle"], ids["broken"]]
    assert graph.closure(ids["broken"]) == [ids["broken"]]


def test_a_run_that_two_runs_wait_for_is_in_a_closure_once():
    specs = [
        spec("base"),
        spec("a", [needs("p")], [Link("p", ir.task_id("base"))]),
        spec("b", [needs("p")], [Link("p", ir.task_id("base"))]),
        spec("top", [needs("a"), needs("b")], [Link("a", ir.task_id("a")), Link("b", ir.task_id("b"))]),
    ]
    graph, _, ids = built(specs, ["top"])
    assert graph.closure(ids["top"]) == [ids["top"], ids["a"], ids["b"], ids["base"]]


def test_a_chain_to_a_run_is_the_shortest_one():
    specs = [
        spec("broken"),
        spec("short", [needs("p")], [Link("p", ir.task_id("broken"))]),
        spec("long1", [needs("p")], [Link("p", ir.task_id("broken"))]),
        spec("long2", [needs("p")], [Link("p", ir.task_id("long1"))]),
        spec(
            "final",
            [needs("a"), needs("b")],
            [Link("a", ir.task_id("short")), Link("b", ir.task_id("long2"))],
        ),
    ]
    graph, _, ids = built(specs, ["final"])
    assert graph.chains(ids["broken"]) == [[ids["final"], ids["short"], ids["broken"]]]


def test_the_linked_parameters_of_a_run_are_the_ones_a_link_fixes_or_sweeps():
    graph, table, ids = built(chain_specs(), ["final"])
    assert graph.linked(ids["broken"], table) == {"x"}
    assert graph.linked(ids["middle"], table) == set()
    assert graph.linked(ids["final"], table) == set()


def test_a_parameter_a_link_sweeps_is_linked_as_well_as_one_it_fixes():
    specs = [
        spec("gen", [value("x"), value("y")]),
        spec(
            "top",
            [needs("g")],
            [Link("g", ir.task_id("gen"), fixed=(("y", encode(1)),), each=(Each("x", ir.EachKind.LIST, (encode(1), encode(2))),))],
        ),
    ]  # fmt: skip
    graph, table, ids = built(specs, ["top"])
    producers = [r for r, run in graph.runs.items() if table[run.task].name == "gen"]
    assert len(producers) == 2
    for producer in producers:
        assert graph.linked(producer, table) == {"x", "y"}
    assert graph.linked(ids["top"], table) == set()


def test_the_sources_a_run_needs_are_known_only_when_it_and_all_it_waits_for_are_sources():
    specs = [
        spec("lib", kind=ir.Kind.SOURCE),
        spec("gen", [needs("l")], [Link("l", ir.task_id("lib"))], kind=ir.Kind.SOURCE),
        spec("task", [needs("g")], [Link("g", ir.task_id("gen"))]),
    ]
    graph, table, ids = built(specs, ["task"])
    assert graph.sources_of(ids["gen"], table) == {ids["gen"], ids["lib"]}
    assert graph.sources_of(ids["lib"], table) == {ids["lib"]}
    assert graph.sources_of(ids["task"], table) is None


def test_a_run_that_waits_for_a_fan_out_that_isnt_expanded_has_no_known_sources():
    graph, table, ids = built(fan_out_specs(), ["deferred"])
    assert graph.sources_of(ids["deferred"], table) is None


def test_the_pending_run_of_a_fan_out_that_isnt_expanded_is_the_run_it_awaits():
    graph, _, ids = built(fan_out_specs(), ["deferred"])
    assert graph.pending_run([ids["deferred"]]) == ids["props"]


def test_the_pending_run_of_a_task_is_a_producer_its_runs_wait_for():
    graph, _, ids = built(chain_specs(), ["final"])
    assert graph.pending_run([ids["broken"]]) is None
    assert graph.pending_run([ids["middle"]]) == ids["broken"]
    assert graph.pending_run([ids["broken"], ids["final"]]) == ids["middle"]
