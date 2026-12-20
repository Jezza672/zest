"""Lowering of `needs`, `each`, `choose` and parameters; type converters; fan-out keys; running with arguments."""

import pickle
import sys
import textwrap

import pytest

from zest.core import ir
from zest.core.errors import CallbackError, UsageError
from zest.core.expand import Expander
from zest.exec import protocol
from zest.exec.runtime import Runtime
from zest.frontend import importhook, loader, lower, points
from zest.frontend.callbacks import Callbacks
from zest.state import layout


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    yield root
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def lowered(project, source):
    path = project / "Zestfile.py"
    path.write_text(textwrap.dedent(source))
    cb = Callbacks()
    loaded = loader.load(str(project), str(path))
    return loaded, lower.lower(loaded, cb).public, cb


def slots(spec):
    return {s.name: s for s in spec.params}


# lowering ------------------------------------------------------------------------------------------------


def test_parameters_roles_defaults_and_unkeyed(project):
    _, specs, _ = lowered(
        project,
        """
        from pathlib import Path
        from zest import Out, Scratch, Unkeyed, needs

        def dep(): pass

        def t(top: str, width: int = 32, jobs: Unkeyed[int] = 8, srcs=needs(dep), *args: str,
              out: Out, tmp: Scratch, recipe: Path = Path("flows/x.cfg")):
            pass
        """,
    )
    s = slots(specs["t"])
    assert s["top"].role == ir.Role.VALUE and s["top"].default is None and s["top"].type_ref == "str"
    assert s["width"].default.text == "32" and s["width"].type_ref == "int"
    assert s["jobs"].keyed is False and s["jobs"].type_ref == "int"
    assert s["srcs"].role == ir.Role.NEEDS and not s["srcs"].settable
    assert s["args"].role == ir.Role.ARGS and not s["args"].settable
    assert s["out"].role == ir.Role.OUT and s["tmp"].role == ir.Role.SCRATCH
    assert s["recipe"].default.text == str(project / "flows" / "x.cfg")  # against the Zestfile's directory
    assert [p.name for p in specs["t"].params][:3] == ["top", "width", "jobs"]


def test_links_fixed_values_each_and_decorator_form(project):
    _, specs, _ = lowered(
        project,
        """
        from zest import needs, each

        def gen(): pass
        def sim(seed: int, width: int = 1): pass

        @needs(gen)
        def build(): pass

        def regress(a=needs(sim, width=8, seed=each(range(3))), b=needs(sim, seed=5)):
            pass
        """,
    )
    assert [(l.param, l.target) for l in specs["build"].links] == [(None, specs["gen"].id)]
    a, b = specs["regress"].links
    assert a.param == "a" and a.target == specs["sim"].id
    assert [(n, e.text) for n, e in a.fixed] == [("width", "8")]
    [each] = a.each
    assert each.param == "seed" and each.kind == ir.EachKind.LIST and [e.text for e in each.values] == ["0", "1", "2"]
    assert [(n, e.text) for n, e in b.fixed] == [("seed", "5")] and b.each == ()


def test_each_over_a_generator_is_read_once(project):
    _, specs, _ = lowered(
        project,
        """
        from zest import needs, each
        def sim(seed: int): pass
        def r(x=needs(sim, seed=each(i * 2 for i in range(3)))): pass
        """,
    )
    assert [e.text for e in specs["r"].links[0].each[0].values] == ["0", "2", "4"]


def test_each_over_a_task_and_over_a_function(project):
    _, specs, cb = lowered(
        project,
        """
        from zest import needs, each
        def props(): return [1]
        def sim(seed: int): pass
        def a(x=needs(sim, seed=each(props))): pass
        def b(x=needs(sim, seed=each(lambda n: range(n)))): pass
        """,
    )
    [ea] = specs["a"].links[0].each
    assert ea.kind == ir.EachKind.TASK and ea.target == specs["props"].id
    [eb] = specs["b"].links[0].each
    assert eb.kind == ir.EachKind.CALLBACK and eb.args == ("n",)
    assert "n" in slots(specs["b"]) and slots(specs["b"])["n"].default is None  # `n` becomes a parameter
    three = cb.values.encode(3)
    assert [e.text for e in cb.each(eb.callback, (("n", three),))] == ["0", "1", "2"]


def test_a_function_given_to_each_that_raises_is_reported(project):
    _, specs, cb = lowered(
        project,
        """
        from zest import needs, each
        def sim(seed: int): pass
        def b(x=needs(sim, seed=each(lambda n: 1 // 0))): pass
        """,
    )
    cb_id = specs["b"].links[0].each[0].callback
    got = cb.each(cb_id, (("n", cb.values.encode(1)),))
    assert isinstance(got, CallbackError) and "ZeroDivisionError" in got.message


def test_a_self_sweep_is_a_slot_with_a_sweep_and_no_default(project):
    _, specs, _ = lowered(
        project,
        """
        from zest import each
        def sim(seed: int = each(range(4))): pass
        """,
    )
    seed = slots(specs["sim"])["seed"]
    assert seed.default is None and seed.sweep.kind == ir.EachKind.LIST and len(seed.sweep.values) == 4


def test_choose_adds_a_parameter_with_the_choices(project):
    _, specs, cb = lowered(
        project,
        """
        from zest import needs, choose
        def fpga_flow(): pass
        def asic_flow(): pass
        def flow(impl=needs(choose("target", fpga=fpga_flow, asic=asic_flow, default="fpga"))): pass
        """,
    )
    [link] = specs["flow"].links
    assert link.target is None and [label for label, _ in link.choose.branches] == [
        "fpga",
        "asic",
    ]
    target = slots(specs["flow"])["target"]
    assert target.default.text == "fpga" and target.type_ref == "Literal['fpga', 'asic']"
    assert cb.convert(specs["flow"].id, "target", "fpag").message.endswith("Did you mean `fpga`?")


def test_needs_must_name_a_task_of_the_zestfile(project):
    with pytest.raises(UsageError, match="takes a task or a source"):
        lowered(project, "from zest import needs\ndef t(x=needs(len)): pass\n")


def test_a_source_is_hidden_and_always_evaluated(project):
    _, specs, _ = lowered(project, "from zest import source\n@source\ndef s(): return 1\n")
    assert specs["s"].kind == ir.Kind.SOURCE and specs["s"].hidden and specs["s"].flags & ir.Flag.ALWAYS


def test_cached_with_and_without_arguments(project):
    _, specs, _ = lowered(
        project,
        """
        from zest import cached
        @cached
        def a(): pass
        @cached(local=["x"])
        def b(): pass
        """,
    )
    assert specs["a"].flags & ir.Flag.CACHED and specs["b"].flags & ir.Flag.CACHED


def test_an_unencodable_default_is_a_stand_in_the_task_takes_from_its_own_signature(
    project,
):
    _, specs, _ = lowered(project, "def t(x=object()): pass\n")
    assert slots(specs["t"])["x"].default.tag.startswith("unencodable:")


def test_expansion_over_lowered_specs_end_to_end(project):
    _, specs, cb = lowered(
        project,
        """
        from zest import needs, each
        def sim(seed: int, config: str = "small"): pass
        def regress(runs=needs(sim, seed=each(range(3)))): pass
        """,
    )
    table = {s.id: s for s in specs.values()}
    graph = Expander(table, {"config": "large"}, cb)([specs["regress"].id])
    [edge] = graph.edges[graph.requested[0]]
    assert edge.swept == ("seed",) and len(edge.producers) == 3
    assert {dict(graph.runs[p].own)["config"].text for p in edge.producers} == {"large"}


# keys ----------------------------------------------------------------------------------------------------


def test_key_classes_are_named_tuples_that_pickle():
    key = points.key_class(("seed", "my_config"))
    assert key is points.key_class(("seed", "my_config"))
    value = key(3, "small")
    assert value.seed == 3 and value.my_config == "small" and value == (3, "small")
    assert pickle.loads(pickle.dumps(value)) == value
    assert type(pickle.loads(pickle.dumps(value))) is key
    assert key._fields == ("seed", "my_config")


def test_a_point_map_finds_results_by_value_or_tuple_and_keeps_order():
    one = points.key_class(("seed",))
    m = points.PointMap({one(4): "a", one(2): "b"})
    assert m[4] == "a" and m[one(2)] == "b" and list(m.values()) == ["a", "b"]
    with pytest.raises(KeyError):
        m[9]
    two = points.key_class(("seed", "config"))
    m2 = points.PointMap({two(3, "small"): "x"})
    assert m2[3, "small"] == "x"


# the runtime ---------------------------------------------------------------------------------------------


def run_task(project, source, **fields):
    path = project / "Zestfile.py"
    path.write_text(textwrap.dedent(source))
    importhook.install(str(project))
    digest = importhook.register(str(path)).digest
    lay = layout.Layout(str(project))
    layout.store_snapshot(lay, digest, path.read_bytes())
    module = importhook.module_name(str(project), str(path))
    name = fields.pop("name")
    item = protocol.WorkItem(
        invocation="i",
        run="r",
        task=protocol.TaskRef(
            f"{path}:{name}",
            ir.Locator(str(path), module, name),
            (protocol.Snapshot(module, str(path), digest),),
        ),
        log=str(project / "log"),
        **fields,
    )
    return Runtime(str(project)).run(item)


def test_the_runtime_passes_values_results_mappings_and_directories(project):
    key = points.key_class(("seed",))
    out = project / "zest-out" / "t" / "abc"
    inputs = {
        "one": ("one", pickle.dumps("single")),
        "many": (
            "many",
            ("seed",),
            (((2,), pickle.dumps("r2")), ((1,), pickle.dumps("r1"))),
        ),
        "none": ("one", pickle.dumps(None)),
    }
    envelope = run_task(
        project,
        """
        def t(width, one=None, many=None, none=1, *, out, tmp):
            from pathlib import Path
            assert isinstance(out, Path) and out.is_dir() and Path(tmp).is_dir()
            return [width, one, list(many), list(many.values()), many[2], none]
        """,
        name="t",
        values=(("width", pickle.dumps(8), None),),
        inputs=pickle.dumps(inputs),
        outs=(("out", str(out)),),
        scratch=("tmp",),
    )
    assert envelope.status == protocol.Status.OK, envelope.error
    assert pickle.loads(envelope.value) == [
        8,
        "single",
        [key(2), key(1)],
        ["r2", "r1"],
        "r2",
        None,
    ]
    assert out.is_dir()


def test_the_runtime_passes_positional_parameters_before_varargs(project):
    envelope = run_task(
        project,
        "def t(a, b=2, *args, c=3):\n    return [a, b, list(args), c]\n",
        name="t",
        values=(
            ("a", pickle.dumps(1), None),
            ("b", pickle.dumps(5), None),
            ("c", pickle.dumps(9), None),
        ),
        args=(pickle.dumps("x"), pickle.dumps("y")),
    )
    assert pickle.loads(envelope.value) == [1, 5, ["x", "y"], 9]


def test_values_given_by_a_link_for_a_shared_parameter_carry_its_tag(project):
    _, specs, _ = lowered(
        project,
        """
        from zest import choose, each, needs, parameter

        @parameter
        def tool(name: str = "x"):
            return name.upper()

        def build(tool): pass
        def other(tool): pass
        def swept(b=needs(build, tool=each(["p", "q"]))): pass
        def fixed(b=needs(build, tool="p")): pass
        def chosen(b=needs(choose("flow", one=build, two=other), tool="p")): pass
        """,
    )
    tag = slots(specs["build"])["tool"].type_ref
    assert tag.startswith("param:")
    [swept] = specs["swept"].links
    assert [e.tag for e in swept.each[0].values] == [tag, tag]
    assert [e.text for e in swept.each[0].values] == ["p", "q"]
    [fixed] = specs["fixed"].links
    assert [e.tag for _, e in fixed.fixed] == [tag]
    [chosen] = specs["chosen"].links
    assert [e.tag for _, e in chosen.fixed] == [tag]


# fixes -------------------------------------------------------------------------------------------------


def test_each_over_an_enum_class_or_any_iterable_is_a_list_of_values(project):
    _, specs, _ = lowered(
        project,
        """
        import enum
        from zest import needs, each

        class Color(enum.Enum):
            RED = 1
            BLUE = 2

        def sim(color): pass
        def a(x=needs(sim, color=each(Color))): pass
        def b(x=needs(sim, color=each({"p": 1, "q": 2}))): pass
        """,
    )
    assert [e.text for e in specs["a"].links[0].each[0].values] == ["RED", "BLUE"]
    assert [e.text for e in specs["b"].links[0].each[0].values] == ["p", "q"]


def test_each_over_something_that_isnt_iterable_is_an_error(project):
    with pytest.raises(UsageError):
        lowered(
            project,
            "from zest import needs, each\ndef s(x): pass\ndef t(r=needs(s, x=each(5))): pass\n",
        )


def test_a_link_finds_a_task_by_the_name_it_is_bound_to(project):
    _, specs, _ = lowered(
        project,
        """
        from zest import needs, cached

        def _impl(): pass
        build = cached(_impl)
        def use(b=needs(build)): pass
        """,
    )
    assert specs["use"].links[0].target == specs["build"].id


def test_a_link_to_a_task_bound_to_a_private_name_has_a_spec_that_cant_be_run_by_name(project):
    loaded, specs, _ = lowered(
        project,
        """
        from zest import needs, cached

        def _impl(): pass
        _hidden = cached(_impl)
        def use(b=needs(_hidden)): pass
        """,
    )
    linked = lower.lower(loaded).linked
    key = specs["use"].links[0].target
    assert linked[key].locator.name == "_hidden" and not linked[key].named
    assert linked[key].full_path == f"{loaded.path}:_hidden"
    assert "_hidden" not in specs and "_impl" not in specs


def test_a_link_to_a_task_with_no_name_is_identified_by_the_link(project):
    loaded, specs, _ = lowered(
        project,
        """
        from zest import needs, cached

        def use(b=needs(cached(lambda: 1))): pass
        """,
    )
    linked = lower.lower(loaded).linked
    key = specs["use"].links[0].target
    assert linked[key].locator.name == "use.b" and not linked[key].named
    assert linked[key].full_path == f"{loaded.path}:use.b"
    assert loader.find(loaded, "use.b") is not None


def test_a_tasks_own_parameter_wins_over_a_function_given_to_each(project):
    _, specs, _ = lowered(
        project,
        """
        from zest import needs, each
        def sim(seed: int): pass
        def r(x=needs(sim, seed=each(lambda n: range(n))), n: int = 3): pass
        """,
    )
    n = slots(specs["r"])["n"]
    assert n.type_ref == "int" and n.default.text == "3"
    assert [p.name for p in specs["r"].params] == ["x", "n"]


def test_relative_paths_in_links_are_made_absolute_against_the_zestfile(project):
    _, specs, _ = lowered(
        project,
        """
        from pathlib import Path
        from zest import needs, each
        def sim(cfg: Path, other: Path): pass
        def r(x=needs(sim, cfg=Path("a/b.cfg"), other=each([Path("p"), Path("/abs")]))): pass
        """,
    )
    [link] = specs["r"].links
    assert dict(link.fixed)["cfg"].text == str(project / "a" / "b.cfg")
    assert [e.text for e in link.each[0].values] == [str(project / "p"), "/abs"]


@pytest.mark.parametrize("result", [[1, 2], (1, 2), range(1, 3)])
def test_result_values_reads_an_ordered_collection_of_values(result):
    got = Callbacks().result_values(pickle.dumps(result))
    assert not isinstance(got, CallbackError)
    assert [e.text for e in got] == ["1", "2"]


@pytest.mark.parametrize("result", [5, None, "abc", b"abc", 2.5, {1, 2}, frozenset({1}), {1: "a"}])
def test_result_values_rejects_what_isnt_an_ordered_collection(result):
    got = Callbacks().result_values(pickle.dumps(result), "sim", "seeds", "source")
    assert isinstance(got, CallbackError)
    assert got.message.startswith(f"sim: each(seeds) needs a list, but source seeds returned {type(result).__name__}")


def test_result_values_tells_the_author_to_sort_a_set():
    got = Callbacks().result_values(pickle.dumps({1, 2}), "sim", "seeds", "source")
    assert isinstance(got, CallbackError) and "Sort it first" in got.message
    other = Callbacks().result_values(pickle.dumps("x"), "sim", "seeds", "source")
    assert isinstance(other, CallbackError) and "Sort" not in other.message


def test_result_values_reports_unreadable_bytes_and_unencodable_values():
    cb = Callbacks()
    unreadable = cb.result_values(b"not a pickle", "sim", "seeds", "task")
    unencodable = cb.result_values(pickle.dumps([object]), "sim", "seeds", "task")
    assert isinstance(unreadable, CallbackError) and "can't read the result of task seeds" in unreadable.message
    assert (
        isinstance(unencodable, CallbackError)
        and "can't use a value in the result of task seeds" in unencodable.message
    )
    assert isinstance(cb.result_values(None), CallbackError)
