"""Expansion over plain specs (wiki Architecture §4): value flow, shared runs, fan-outs, choices, deferred nodes."""

import pytest

from zest.core import ir
from zest.core.check import check
from zest.core.decide import Action, Decision, Reason, RunFacts, action_for
from zest.core.encoding import encode
from zest.core.errors import CallbackError, UsageError
from zest.core.expand import Expander
from zest.core.ir import Choose, Each, Link, ParamSlot, TaskSpec

NO_FLAGS = ir.Flag(0)


def spec(name, params=(), links=(), kind=ir.Kind.TASK, flags=NO_FLAGS):
    return TaskSpec(
        id=ir.task_id(name),
        full_path=name,
        locator=ir.Locator("/z", "m", name),
        kind=kind,
        flags=flags,
        name=name,
        params=tuple(params),
        links=tuple(links),
    )


def value(name, default=None, keyed=True, sweep=None):
    return ParamSlot(
        name,
        ir.Role.VALUE,
        "",
        None if default is None else encode(default),
        keyed,
        True,
        sweep,
    )


def needs_slot(name):
    return ParamSlot(name, ir.Role.NEEDS, "", None, True, False)


def tid(name):
    return ir.task_id(name)


def each_list(param, values):
    return Each(param, ir.EachKind.LIST, tuple(encode(v) for v in values))


class Ask:
    """Converts by guessing: digits are ints, anything else is text. Callbacks are a dict of functions."""

    def __init__(self, callbacks=None):
        self.callbacks = callbacks or {}

    def convert(self, task, name, raw):
        if raw == "bad":
            return CallbackError(f"can't read `{raw}` for `{name}`")
        return encode(int(raw) if raw.isdigit() else raw)

    def each(self, callback, assignment):
        return [encode(v) for v in self.callbacks[callback](**{n: e.text for n, e in assignment})]


def build(specs, requested, raw=None, ask=None):
    table = {s.id: s for s in specs}
    expander = Expander(table, raw or {}, ask or Ask())
    return expander, expander([tid(r) for r in requested]), table


def names(graph, table, ids):
    return [table[graph.runs[r].task].name for r in ids]


def texts(run):
    return {n: e.text for n, e in run.own}


def test_a_dependency_runs_before_its_dependant_and_is_one_edge():
    specs = [spec("gen"), spec("greet", [needs_slot("f")], [Link("f", tid("gen"))])]
    _, graph, table = build(specs, ["greet"])
    assert names(graph, table, graph.order) == ["gen", "greet"]
    [edge] = graph.edges[graph.requested[0]]
    assert edge.param == "f" and edge.swept == () and len(edge.producers) == 1


def test_decorator_link_has_no_parameter():
    specs = [spec("gen"), spec("build", links=[Link(None, tid("gen"))])]
    _, graph, _ = build(specs, ["build"])
    assert graph.edges[graph.requested[0]][0].param is None


def test_a_shared_dependency_is_one_run():
    specs = [
        spec("base"),
        spec("a", [needs_slot("x")], [Link("x", tid("base"))]),
        spec("b", [needs_slot("x")], [Link("x", tid("base"))]),
    ]
    _, graph, table = build(specs, ["a", "b"])
    assert sorted(names(graph, table, graph.order)) == ["a", "b", "base"]


def test_the_same_task_requested_twice_is_one_run():
    _, graph, _ = build([spec("a")], ["a", "a"])
    assert len(graph.runs) == 1 and len(graph.requested) == 1


def test_value_order_fixed_beats_flow_beats_command_line_beats_default():
    synth = spec("synth", [value("width", 32), value("top", "soc"), value("board", "small")])
    outer = spec(
        "outer",
        [value("top", "soc"), value("width", 5), needs_slot("a"), needs_slot("b")],
        [Link("a", synth.id, fixed=(("width", encode(8)),)), Link("b", synth.id)],
    )
    root = spec(
        "root",
        [needs_slot("o")],
        [Link("o", outer.id, fixed=(("top", encode("fixedtop")), ("width", encode(5))))],
    )
    raw = {"width": "16", "top": "alu", "board": "large"}
    _, graph, table = build([synth, outer, root], ["root"], raw)
    runs = [graph.runs[r] for r in graph.order if table[graph.runs[r].task].name == "synth"]
    got = sorted((texts(r)["width"], texts(r)["top"], texts(r)["board"]) for r in runs)
    # fixed 8 beats the dependant's own width (5); the dependant's top (fixed by its own link) beats the
    # command line; the command line beats the default for board; the dependant's width (5) beats the
    # command line for the plain link
    assert got == [("5", "fixedtop", "large"), ("8", "fixedtop", "large")]
    _, graph, table = build([synth, outer, root], ["synth"], raw)
    [run] = [graph.runs[r] for r in graph.requested]
    assert texts(run) == {"width": "16", "top": "alu", "board": "large"}
    _, graph, table = build([synth], ["synth"])
    assert texts(graph.runs[graph.requested[0]]) == {
        "width": "32",
        "top": "soc",
        "board": "small",
    }


def test_a_value_flows_from_the_dependant_by_name():
    dep = spec("dep", [value("name", "dep-default")])
    top = spec("top", [value("name", "top-default"), needs_slot("d")], [Link("d", dep.id)])
    _, graph, _ = build([dep, top], ["top"], {"name": "shared"})
    assert all(texts(r)["name"] == "shared" for r in graph.runs.values())
    _, graph, _ = build([dep, top], ["top"])
    assert {texts(r)["name"] for r in graph.runs.values() if r.task == dep.id} == {"top-default"}


def test_runs_that_differ_only_in_an_unkeyed_value_stay_two_with_one_location():
    t = spec("synth", [value("top", "soc"), value("jobs", 8, keyed=False)])
    from_two = spec(
        "both",
        [needs_slot("a"), needs_slot("b")],
        [
            Link("a", t.id, fixed=(("jobs", encode(1)),)),
            Link("b", t.id, fixed=(("jobs", encode(2)),)),
        ],
    )
    _, graph, _ = build([t, from_two], ["both"])
    synth_runs = [r for r in graph.runs.values() if r.task == t.id]
    assert len(synth_runs) == 2
    assert len({r.location_hash for r in synth_runs}) == 1
    assert len({r.id for r in synth_runs}) == 2


def test_the_location_hash_follows_keyed_values_and_dependencies():
    dep = spec("dep", [value("width", 1)])
    t = spec("t", [value("top", "a"), needs_slot("d")], [Link("d", dep.id)])
    _, g1, _ = build([dep, t], ["t"], {"width": "1"})
    _, g2, _ = build([dep, t], ["t"], {"width": "2"})

    def h(g):
        return g.runs[g.requested[0]].location_hash

    assert len(h(g1)) == 12 and h(g1) != h(g2)


def test_each_makes_a_run_per_value_in_sweep_order_and_a_mapping_edge():
    sim = spec("sim", [value("seed")])
    reg = spec(
        "reg",
        [needs_slot("runs")],
        [Link("runs", sim.id, each=(each_list("seed", [4, 2, 9, 0]),))],
    )
    _, graph, _ = build([sim, reg], ["reg"])
    [edge] = graph.edges[graph.requested[0]]
    assert edge.swept == ("seed",)
    assert [texts(graph.runs[p])["seed"] for p in edge.producers] == [
        "4",
        "2",
        "9",
        "0",
    ]
    assert [[e.text for e in pt] for pt in edge.points] == [["4"], ["2"], ["9"], ["0"]]


def test_several_each_values_give_every_combination_in_declared_order():
    sim = spec("sim", [value("seed"), value("config")])
    link = Link(
        "r",
        sim.id,
        each=(each_list("config", ["small", "large"]), each_list("seed", range(3))),
    )
    reg = spec("reg", [needs_slot("r")], [link])
    _, graph, _ = build([sim, reg], ["reg"])
    [edge] = graph.edges[graph.requested[0]]
    assert edge.swept == ("config", "seed")
    assert len(edge.producers) == 6
    assert [[e.text for e in pt] for pt in edge.points] == [[c, str(i)] for c in ("small", "large") for i in range(3)]
    assert [(texts(graph.runs[p])["config"], texts(graph.runs[p])["seed"]) for p in edge.producers] == [
        (c, str(i)) for c in ("small", "large") for i in range(3)
    ]


def test_each_over_a_function_of_parameters_uses_the_dependants_values():
    sim = spec("sim", [value("seed")])
    cb = Each("seed", ir.EachKind.CALLBACK, callback="cb", args=("n",))
    reg = spec("reg", [value("n"), needs_slot("r")], [Link("r", sim.id, each=(cb,))])
    ask = Ask({"cb": lambda n: range(int(n))})
    _, graph, _ = build([sim, reg], ["reg"], {"n": "3"}, ask)
    assert len(graph.edges[graph.requested[0]][0].producers) == 3


def test_check_rejects_a_link_that_fixes_or_sweeps_a_parameter_the_target_lacks():
    sim = spec("sim", [value("seed", 0)])
    swept = spec("swept", [needs_slot("r")], [Link("r", sim.id, each=(each_list("sed", [1]),))])
    fixed = spec("fixed", [needs_slot("r")], [Link("r", sim.id, fixed=(("sed", encode(1)),))])
    for task in (swept, fixed):
        _, graph, table = build([sim, task], [task.name])
        [error] = check(graph, table)
        assert f"`{task.name}` fixes `sed`, which `sim` doesn't take" == str(error)
    _, graph, table = build(
        [
            sim,
            spec(
                "ok",
                [needs_slot("r")],
                [Link("r", sim.id, fixed=(("seed", encode(1)),))],
            ),
        ],
        ["ok"],
    )
    assert check(graph, table) == []


def test_check_looks_at_every_branch_of_a_choice():
    a, b = spec("a", [value("x")]), spec("b")
    choose = Choose("t", (("a", a.id), ("b", b.id)), None)
    top = spec(
        "top",
        [value("t"), needs_slot("i")],
        [Link("i", None, fixed=(("x", encode(1)),), choose=choose)],
    )
    _, graph, table = build([a, b, top], ["top"], {"t": "a"})
    [error] = check(graph, table)
    assert "`b`" in str(error)


def sim_with_sweep():
    return spec("sim", [value("seed", sweep=each_list("seed", range(4)))])


def test_a_self_sweep_without_a_value_runs_every_point():
    _, graph, _ = build([sim_with_sweep()], ["sim"])
    assert [texts(graph.runs[r])["seed"] for r in graph.requested] == [
        "0",
        "1",
        "2",
        "3",
    ]


def test_a_self_sweep_with_a_command_line_value_runs_one_point():
    _, graph, _ = build([sim_with_sweep()], ["sim"], {"seed": "3"})
    assert [texts(graph.runs[r])["seed"] for r in graph.requested] == ["3"]


def test_a_dependant_gets_a_mapping_unless_it_fixes_the_swept_name():
    sim = sim_with_sweep()
    unfixed = spec("unfixed", [needs_slot("r")], [Link("r", sim.id)])
    fixed = spec("fixed", [needs_slot("r")], [Link("r", sim.id, fixed=(("seed", encode(3)),))])
    own = spec("own", [value("seed", 2), needs_slot("r")], [Link("r", sim.id)])
    expected = {
        "unfixed": ("seed", ["0", "1", "2", "3"]),
        "fixed": (None, ["3"]),
        "own": (None, ["2"]),
    }
    for name, (swept, seeds) in expected.items():
        _, graph, _ = build([sim, unfixed, fixed, own], [name])
        [edge] = graph.edges[graph.requested[0]]
        assert edge.swept == ((swept,) if swept else ()), name
        assert [texts(graph.runs[p])["seed"] for p in edge.producers] == seeds, name


def test_a_command_line_value_narrows_a_sweep_but_keeps_the_mapping():
    sim = sim_with_sweep()
    unfixed = spec("unfixed", [needs_slot("r")], [Link("r", sim.id)])
    _, graph, _ = build([sim, unfixed], ["unfixed"], {"seed": "3"})
    [edge] = graph.edges[graph.requested[0]]
    assert edge.swept == ("seed",)
    assert [texts(graph.runs[p])["seed"] for p in edge.producers] == ["3"]
    assert [[e.text for e in pt] for pt in edge.points] == [["3"]]


def test_choose_follows_the_value_of_its_parameter():
    fpga, asic = spec("fpga_flow"), spec("asic_flow")
    choose = Choose("target", (("fpga", fpga.id), ("asic", asic.id)), None)
    flow = spec(
        "flow",
        [value("target"), needs_slot("impl")],
        [Link("impl", None, choose=choose)],
    )
    for target, expected in (("fpga", "fpga_flow"), ("asic", "asic_flow")):
        _, graph, table = build([fpga, asic, flow], ["flow"], {"target": target})
        assert names(graph, table, graph.order) == [expected, "flow"]


def test_a_missing_required_value_names_the_task_and_parameter():
    with pytest.raises(UsageError, match=r"`t`.*`top`"):
        build([spec("t", [value("top")])], ["t"])


def test_a_bad_value_reports_the_converters_message():
    with pytest.raises(UsageError, match="can't read"):
        build([spec("t", [value("n", 1)])], ["t"], {"n": "bad"})


@pytest.mark.parametrize(
    ("key", "text"),
    [
        ("widht", "Did you mean `width`"),
        ("zzz", "nothing in this invocation takes `zzz`"),
    ],
)
def test_unknown_names_are_errors_with_suggestions(key, text):
    with pytest.raises(UsageError, match=text):
        build([spec("t", [value("width", 1)])], ["t"], {key: "1"})


def test_a_name_that_only_a_dependency_or_output_slot_has_cant_be_set():
    t = spec("t", [needs_slot("f"), ParamSlot("out", ir.Role.OUT, "", None, True, False)])
    for key in ("f", "out"):
        with pytest.raises(UsageError, match=f"`{key}` of `t` is .*can't be set"):
            build([t], ["t"], {key: "x"})


def test_a_name_taken_only_by_a_dependency_is_accepted():
    dep = spec("dep", [value("width", 1)])
    top = spec("top", [needs_slot("d")], [Link("d", dep.id)])
    build([dep, top], ["top"], {"width": "16"})


def test_a_dependency_cycle_is_an_error():
    a = spec("a", [needs_slot("x")], [Link("x", tid("b"))])
    b = spec("b", [needs_slot("x")], [Link("x", tid("a"))])
    with pytest.raises(UsageError, match="a -> b -> a"):
        build([a, b], ["a"])


def test_each_over_a_task_is_a_deferred_node_until_its_values_arrive():
    props = spec("props")
    prove = spec("prove", [value("prop")])
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    top = spec("from_task", [needs_slot("r")], [link])
    expander, graph, table = build([props, prove, top], ["from_task"])
    assert names(graph, table, graph.order) == ["props", "from_task"]
    [node] = graph.deferred.values()
    consumer = graph.requested[0]
    assert node.consumer == consumer and node.task == prove.id
    assert graph.edges[consumer][0].node == node.id and graph.edges[consumer][0].producers == ()
    [(param, producer)] = node.awaiting
    assert param == "prop" and table[graph.runs[producer].task].name == "props"

    delta = expander.deferred(graph, node.id, {"prop": [encode("p1"), encode("p2"), encode("p3")]})
    assert [texts(r)["prop"] for r in delta.runs] == ["p1", "p2", "p3"]
    assert delta.edge.node is None and delta.edge.swept == ("prop",) and len(delta.edge.producers) == 3
    assert graph.edges[consumer] == [delta.edge] and not graph.deferred


def test_a_deferred_node_with_no_values_gives_an_empty_mapping():
    props, prove = spec("props"), spec("prove", [value("prop")])
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    top = spec("top", [needs_slot("r")], [link])
    expander, graph, _ = build([props, prove, top], ["top"])
    [node] = graph.deferred.values()
    delta = expander.deferred(graph, node.id, {"prop": []})
    assert delta.runs == () and delta.edge.producers == () and delta.edge.swept == ("prop",)


def test_deferred_points_share_runs_with_the_rest_of_the_graph():
    props, prove = spec("props"), spec("prove", [value("prop")])
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    top = spec(
        "top",
        [needs_slot("r"), needs_slot("one")],
        [link, Link("one", prove.id, fixed=(("prop", encode("p1")),))],
    )
    expander, graph, _ = build([props, prove, top], ["top"])
    [node] = graph.deferred.values()
    delta = expander.deferred(graph, node.id, {"prop": [encode("p1"), encode("p2")]})
    assert [texts(r)["prop"] for r in delta.runs] == ["p2"]


def test_action_for_evaluates_a_source():
    assert action_for(RunFacts(kind=ir.Kind.SOURCE)).action == Action.EVALUATE


def test_action_for_runs_a_task_that_isnt_cached():
    d = action_for(RunFacts(flags=ir.Flag(0)))
    assert (d.action, d.reason) == (Action.RUN, Reason.NOT_CACHED)


def test_action_for_runs_a_cached_task_whose_inputs_are_known_because_there_is_no_entry():
    d = action_for(RunFacts(flags=ir.Flag.CACHED))
    assert (d.action, d.reason) == (Action.RUN, Reason.NO_ENTRY)


def test_action_for_says_unknown_for_a_cached_task_with_a_pending_run():
    d = action_for(RunFacts(flags=ir.Flag.CACHED, pending="r1"))
    assert d == Decision(Action.UNKNOWN, Reason.PENDING, ("r1",))


def test_action_for_runs_always_rerun_and_downstream_of_interactive_with_their_reasons():
    assert action_for(RunFacts(flags=ir.Flag.CACHED | ir.Flag.ALWAYS, pending="r1")).reason == Reason.ALWAYS
    assert action_for(RunFacts(flags=ir.Flag.CACHED, rerun=True)).reason == Reason.RERUN
    d = action_for(RunFacts(flags=ir.Flag.CACHED, downstream_of_interactive=True))
    assert (d.action, d.reason) == (Action.RUN, Reason.DOWNSTREAM_OF_INTERACTIVE)


def test_action_for_runs_an_interactive_task():
    assert action_for(RunFacts(flags=ir.Flag.INTERACTIVE)).reason == Reason.INTERACTIVE


def sweep_with_dependency():
    base = spec("base", [value("seed")])
    sim = spec(
        "sim",
        [value("seed", sweep=each_list("seed", range(4))), needs_slot("b")],
        [Link("b", base.id)],
    )
    return base, sim


def test_restrict_keeps_the_chosen_requested_runs_and_what_they_need():
    base, sim = sweep_with_dependency()
    expander, graph, _ = build([base, sim], ["sim"])
    chosen = [graph.requested[2], graph.requested[0]]
    expander.restrict(graph, chosen)
    assert graph.requested == chosen
    assert sorted(texts(graph.runs[r])["seed"] for r in graph.order) == ["0", "0", "2", "2"]
    assert set(graph.order) == set(graph.runs) == set(graph.edges)
    assert all(producer in graph.runs for edges in graph.edges.values() for e in edges for producer in e.producers)


def test_restrict_drops_runs_that_no_chosen_run_needs():
    base, sim = sweep_with_dependency()
    expander, graph, table = build([base, sim], ["sim"])
    expander.restrict(graph, [graph.requested[1]])
    assert names(graph, table, graph.order) == ["base", "sim"]
    assert not graph.dependants(graph.order[:1]) - set(graph.requested)


def test_restrict_forgets_dropped_runs_so_a_later_expansion_makes_them_again():
    props, prove = spec("props"), spec("prove", [value("prop")])
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    top = spec(
        "top", [needs_slot("r"), needs_slot("one")], [link, Link("one", prove.id, fixed=(("prop", encode("p1")),))]
    )
    other = spec("other", [needs_slot("p")], [Link("p", prove.id, fixed=(("prop", encode("p2")),))])
    expander, graph, table = build([props, prove, top, other], ["top", "other"])
    expander.restrict(graph, [graph.requested[0]])
    assert "other" not in names(graph, table, graph.order)
    [node] = graph.deferred.values()
    delta = expander.deferred(graph, node.id, {"prop": [encode("p1"), encode("p2")]})
    assert [texts(r)["prop"] for r in delta.runs] == ["p2"]
    assert set(graph.order) == set(graph.runs)


def test_restrict_keeps_the_runs_a_deferred_fan_out_waits_for_and_drops_the_nodes_of_dropped_consumers():
    props, prove = spec("props"), spec("prove", [value("prop")])
    link = Link("r", prove.id, each=(Each("prop", ir.EachKind.TASK, target=props.id),))
    top = spec("top", [needs_slot("r")], [link])
    other = spec("other", [needs_slot("p")], [Link("p", props.id)])

    expander, graph, table = build([props, prove, top, other], ["top", "other"])
    assert len(graph.deferred) == 1
    expander.restrict(graph, [graph.requested[0]])
    assert sorted(names(graph, table, graph.order)) == ["props", "top"]
    assert len(graph.deferred) == 1

    expander, graph, table = build([props, prove, top, other], ["top", "other"])
    expander.restrict(graph, [graph.requested[1]])
    assert names(graph, table, graph.order) == ["props", "other"]
    assert not graph.deferred
