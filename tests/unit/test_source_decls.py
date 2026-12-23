"""Sources: how declarations become specs, how a worker finds a source again, and a source shared by two tasks."""

import pickle
import sys
import textwrap
from pathlib import Path

import pytest

from zest.core import ir
from zest.core.errors import UsageError
from zest.core.expand import Expander
from zest.core.resources import Capacity, Demand
from zest.exec import protocol, scheduler
from zest.exec.runtime import Runtime
from zest.frontend import declarations as decl
from zest.frontend import importhook, loader, lower
from zest.frontend.callbacks import Callbacks
from zest.state import layout


def forget():
    """Drop what a process remembers about loaded Zestfiles, as a new worker process starts without it."""
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    saved = list(sys.path)
    yield root
    sys.path[:] = saved
    for name in [n for n in sys.modules if n.startswith("zest_plugin_")]:
        del sys.modules[name]
    forget()


def load(project, source, plugin=None, directory=None):
    """Load a Zestfile (in `directory`, the project's root by default) and lower it."""
    if plugin is not None:
        (project / "zest_plugin_x.py").write_text(textwrap.dedent(plugin))
        sys.path.insert(0, str(project))
    where = project if directory is None else project / directory
    where.mkdir(exist_ok=True)
    path = where / "Zestfile.py"
    path.write_text(textwrap.dedent(source))
    loaded = loader.load(str(project), str(path))
    return loaded, lower.lower(loaded, Callbacks(), str(project))


def worker_item(project, spec, loaded):
    path = Path(loaded.path)
    layout.store_snapshot(layout.Layout(str(project)), loaded.digest, path.read_bytes())
    snapshot = protocol.Snapshot(spec.locator.module, str(path), loaded.digest)
    return protocol.WorkItem("i", "r", protocol.TaskRef(spec.full_path, spec.locator, (snapshot,)), str(project / "l"))


# static source declarations ------------------------------------------------------------------------------


def test_a_static_source_is_a_hidden_source_that_is_evaluated_every_time(tmp_path, monkeypatch):
    (tmp_path / "a.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    found = decl.source("a.toml", Path("b.toml"), allow_empty=True)
    assert found.kind == ir.Kind.SOURCE
    assert found.flags & ir.Flag.HIDDEN and found.flags & ir.Flag.ALWAYS
    assert found.static == (("a.toml", Path("b.toml")), True, ())
    with pytest.raises(decl.TaskFailed, match="`b.toml` doesn't exist"):
        found()


def test_a_static_source_that_finds_files_returns_them_as_paths(tmp_path, monkeypatch):
    (tmp_path / "a.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    assert decl.source("a.toml")() == [tmp_path / "a.toml"]


def test_declaring_loading_and_lowering_a_static_source_doesnt_look_at_files(project, monkeypatch):
    from zest.frontend import globbing

    def refuse(*args, **kwargs):
        raise AssertionError("a static source was evaluated")

    monkeypatch.setattr(globbing, "expand", refuse)
    _, specs = load(
        project, "from zest import source, needs\nconfigs = source('a.toml')\ndef t(c=needs(configs)): pass\n"
    )
    assert set(specs.public) == {"configs", "t"}


def test_source_takes_a_function_or_file_names_only():
    for bad in [(3,), (), ("a.toml", print)]:
        with pytest.raises(TypeError, match="file names and globs"):
            decl.source(*bad)
    with pytest.raises(TypeError, match="allow_empty"):
        decl.source(lambda: 1, allow_empty=True)


def test_exclude_belongs_to_a_static_source():
    with pytest.raises(TypeError, match="`exclude` belongs to a static source"):
        decl.source(lambda: 1, exclude=["a"])
    with pytest.raises(TypeError, match="`exclude` belongs to a static source"):
        decl.source(lambda: 1, exclude=[])
    for bad in ("a.sv", [3], 4, {"a.sv": 1}, {"a.sv"}):
        with pytest.raises(TypeError, match="`exclude` takes a list"):
            decl.source("*.sv", exclude=bad)  # ty: ignore[invalid-argument-type]


def test_a_static_source_records_its_exclude_patterns():
    found = decl.source("*.sv", exclude=["vendor/**", Path("x.sv")])
    assert found.static == (("*.sv",), False, ("vendor/**", Path("x.sv")))
    assert found.bind().static == found.static


def test_a_static_source_leaves_out_what_exclude_matches(tmp_path, monkeypatch):
    for name in ["rtl/a.sv", "rtl/old_b.sv", "vendor/c.sv", "vendor/.h/d.sv"]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    monkeypatch.chdir(tmp_path)
    found = decl.source("**/*.sv", exclude=["vendor/**", "rtl/old_*.sv"])()
    assert found == [tmp_path / "rtl" / "a.sv"]


def test_a_static_source_in_a_zestfile_is_hidden_and_named_by_its_variable(project):
    _, specs = load(project, 'from zest import source\nconfigs = source("a.toml")\n')
    assert specs.public["configs"].kind == ir.Kind.SOURCE and specs.public["configs"].hidden
    assert specs.public["configs"].locator.name == "configs" and specs.public["configs"].named


@pytest.mark.parametrize(
    "call",
    [
        'source("rtl/**.sv")',
        'source("a\\\\b.sv")',
        'source("ok.sv", "")',
        'source("ok.sv", exclude=["rtl/**.sv"])',
        'source("ok.sv", exclude=["a\\\\b"])',
        'source("ok.sv", exclude=[""])',
    ],
)
def test_a_pattern_of_the_wrong_shape_is_refused_when_the_zestfile_is_lowered(project, call):
    with pytest.raises(UsageError, match="configs"):
        load(project, f"from zest import source\nconfigs = {call}\n")


# what a source can't declare -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "what"),
    [
        ("@source\ndef s(out: Out): pass", "`Out`"),
        ("@source\ndef s(i: Interactive): pass", "`Interactive`"),
        ("@source\n@cached\ndef s(): pass", "`@cached`"),
        ("@cached\n@source\ndef s(): pass", "`@cached`"),
    ],
)
def test_a_source_that_declares_what_only_a_task_has_is_refused(project, body, what):
    with pytest.raises(UsageError, match="`s` is a source, which can't have .*" + what):
        load(project, f"from zest import source, cached, Out, Interactive\n{body}\n")


@pytest.mark.parametrize("flag", [ir.Flag.TEST, ir.Flag.INTERACTIVE])
def test_a_source_that_is_a_test_or_interactive_is_refused(project, flag):
    (project / "Zestfile.py").write_text("from zest import source\n\n@source\ndef s(): pass\n")
    loaded = loader.load(str(project), str(project / "Zestfile.py"))
    loaded.bound["s"].flags |= flag
    with pytest.raises(UsageError, match="`s` is a source, which can't have"):
        lower.lower(loaded, Callbacks(), str(project))


def test_a_source_may_take_scratch_and_needs_a_task(project):
    _, specs = load(
        project,
        """
        from zest import source, needs, Scratch

        def dep(): pass

        @source
        def s(tmp: Scratch, d=needs(dep)): pass
        """,
    )
    assert specs.public["s"].kind == ir.Kind.SOURCE


# identity and locators -----------------------------------------------------------------------------------

PLUGIN = """
    from zest import source

    configs = source("*.toml", allow_empty=True)

    @source
    def imported():
        return "imported"

    def make(tag):
        @source
        def made():
            return [tag]
        return made

    factory_made = make("from-factory")
    held = [make("held")]
"""


def test_a_source_a_zestfile_binds_is_identified_by_its_file_and_name(project):
    loaded, specs = load(
        project,
        """
        from zest import source

        shown = source("a.toml")
        _private = source("b.toml")
        """,
    )
    shown = specs.public["shown"]
    assert (shown.full_path, shown.locator.name, shown.named) == (f"{loaded.path}:shown", "shown", True)
    assert [s for s in specs.linked.values()] == []
    assert loader.find(loaded, "_private") is loaded.bound["_private"]
    assert "_private" not in loaded.tasks


def test_a_private_name_is_usable_but_not_runnable(project):
    loaded, specs = load(
        project,
        """
        from zest import source, needs

        _private = source("b.toml")

        def use(p=needs(_private)): pass
        """,
    )
    spec = specs.linked[specs.public["use"].links[0].target]
    assert (spec.name, spec.full_path, spec.locator.name, spec.named) == (
        "_private",
        f"{loaded.path}:_private",
        "_private",
        False,
    )


def test_a_source_a_module_binds_is_the_same_source_for_every_zestfile(project):
    zestfile = "from zest import needs\nfrom zest_plugin_x import imported, configs\n\ndef t(a=needs(imported), b=needs(configs)): pass\n"
    first, one = load(project, zestfile, PLUGIN)
    _second, two = load(project, zestfile, directory="other")
    file = str(project / "zest_plugin_x.py")
    assert {s.full_path for s in one.linked.values()} == {f"{file}:imported", f"{file}:configs"}
    assert one.linked.keys() == two.linked.keys()
    spec = next(s for s in one.linked.values() if s.name == "imported")
    assert spec.locator.name == "zest_plugin_x:imported" and spec.locator.directory == str(project)
    assert spec.id == next(s for s in two.linked.values() if s.name == "imported").id
    assert not spec.named
    assert loader.find(first, "zest_plugin_x:imported") is not None


def test_a_source_a_zestfile_gets_from_a_plugin_function_is_bound_to_its_name(project):
    _loaded, specs = load(project, "from zest_plugin_x import make\n\nrtl = make('soc')\n", PLUGIN)
    assert specs.public["rtl"].locator.name == "rtl" and specs.public["rtl"].kind == ir.Kind.SOURCE
    assert specs.linked == {}


def test_a_source_nothing_names_is_identified_by_the_first_link_that_reaches_it(project):
    loaded, specs = load(
        project,
        """
        from zest import choose, each, needs, source

        def prove(seed: int): pass
        def fpga(): pass
        def asic(): pass
        pair = [source("a.toml"), source("b.toml")]

        def lint(cfg=needs(source("lint.toml"))): pass

        @needs(pair[0])
        def build(): pass

        def flow(impl=needs(choose("target", fpga=pair[1], asic=asic)), target: str = "fpga"): pass

        def regress(runs=needs(prove, seed=each(source("seeds.txt")))): pass

        def sweep(seed: int = each(source("more.txt"))): pass
        """,
    )
    found = {s.locator.name: s for s in specs.linked.values()}
    assert set(found) == {"lint.cfg", "build.needs[0]", "flow.impl.fpga", "regress.runs.seed", "sweep.seed"}
    assert {n: s.full_path for n, s in found.items()} == {n: f"{loaded.path}:{n}" for n in found}
    assert all(not s.named for s in found.values())
    for name in found:
        assert loader.find(loaded, name) is not None
    assert loader.find(loaded, "flow.impl.fpga") is loaded.tasks["flow"].fn.__defaults__[0].target.branches["fpga"]
    assert loader.find(loaded, "build.needs[0]") is loaded.module.pair[0]


def test_a_link_path_that_leads_nowhere_finds_nothing(project):
    loaded, _ = load(project, "from zest import needs, source\n\ndef lint(cfg=needs(source('a.toml'))): pass\n")
    for name in ["lint.nothing", "lint.cfg.x", "nothing", "lint.needs[3]", "zest_plugin_none:x"]:
        assert loader.find(loaded, name) is None


def test_the_first_link_in_declaration_order_names_a_source_two_links_reach(project):
    _loaded, specs = load(
        project,
        """
        from zest import needs, source

        shared = [source("a.toml")]

        def alpha(x=needs(shared[0])): pass
        def beta(y=needs(shared[0])): pass
        """,
    )
    (spec,) = specs.linked.values()
    assert spec.locator.name == "alpha.x" and spec.name == "source('a.toml')"
    assert specs.public["beta"].links[0].target == spec.table_key


def test_an_unnamed_plugin_source_is_accepted_and_found_by_its_link(project):
    loaded, specs = load(
        project,
        "from zest import needs\nfrom zest_plugin_x import held\n\ndef t(x=needs(held[0])): pass\n",
        PLUGIN,
    )
    (spec,) = specs.linked.values()
    assert spec.locator.name == "t.x" and spec.full_path == f"{loaded.path}:t.x"
    found = loader.find(loaded, "t.x")
    assert found is not None and found.kind == ir.Kind.SOURCE


def test_an_unnamed_static_source_is_shown_by_its_call_and_a_long_list_is_cut(project):
    _, specs = load(
        project,
        """
        from zest import needs, source

        def t(a=needs(source("a.toml")), b=needs(source("a.toml", "b/*.yaml", "c.txt", "d.txt"))): pass
        """,
    )
    assert sorted(s.name for s in specs.linked.values()) == ["source('a.toml')", "source('a.toml', 'b/*.yaml', …)"]


def test_a_task_of_another_zestfile_is_refused(project):
    other = project / "sub"
    other.mkdir()
    (other / "Zestfile.py").write_text("def theirs(): pass\n")
    theirs = loader.load(str(project), str(other / "Zestfile.py")).tasks["theirs"]
    (project / "Zestfile.py").write_text("")
    mine = loader.load(str(project), str(project / "Zestfile.py"))
    mine.tasks["x"] = decl.TaskDecl(lambda: None)
    mine.tasks["x"].links.append(decl.needs(theirs))
    with pytest.raises(UsageError, match="belongs to another Zestfile"):
        lower.lower(mine, Callbacks())


# a worker finds a source again ---------------------------------------------------------------------------

ANONYMOUS = """
    from zest import needs, source
    from zest_plugin_x import held, configs

    pair = [source("a.toml"), source("b.toml")]

    def build(a=needs(pair[0]), b=needs(pair[1]), c=needs(held[0]), d=needs(configs)):
        return a
"""


def test_a_worker_finds_every_source_the_invoker_lowered_by_its_locator(project):
    (project / "a.toml").write_text("")
    (project / "b.toml").write_text("")
    loaded, specs = load(project, ANONYMOUS, PLUGIN)
    invoker = {s.locator.name: (s, loaded.tasks["build"]) for s in specs.linked.values()}
    assert set(invoker) == {"build.a", "build.b", "build.c", "zest_plugin_x:configs"}
    wanted = {}
    for name in invoker:
        decl_found = loader.find(loaded, name)
        assert decl_found is not None
        wanted[name] = (decl_found.static, decl_found.fn.__name__)
    forget()  # a worker has loaded nothing yet
    runtime = Runtime(str(project))
    for spec, _ in invoker.values():
        _, found = runtime._locate(worker_item(project, spec, loaded))
        assert found.kind == ir.Kind.SOURCE
        assert (found.static, found.fn.__name__) == wanted[spec.locator.name]


def test_two_unnamed_static_sources_stay_apart_when_a_worker_evaluates_each(project):
    (project / "a.toml").write_text("")
    (project / "b.toml").write_text("")
    loaded, specs = load(project, ANONYMOUS, PLUGIN)
    forget()
    runtime = Runtime(str(project))
    found = {}
    for spec in specs.linked.values():
        envelope = runtime.run(worker_item(project, spec, loaded))
        assert envelope.status == protocol.Status.OK, envelope.error
        assert envelope.value is not None
        found[spec.locator.name] = pickle.loads(envelope.value)
    assert found["build.a"] == [project / "a.toml"]
    assert found["build.b"] == [project / "b.toml"]
    assert found["zest_plugin_x:configs"] == [project / "a.toml", project / "b.toml", project / "pyproject.toml"]
    assert found["build.c"] == ["held"]


def test_a_source_no_zestfile_owns_runs_in_the_project_root(project):
    (project / "root.toml").write_text("")
    (project / "sub").mkdir()
    (project / "sub" / "sub.toml").write_text("")
    plugin = 'from zest import source\n\nfound = source("*.toml")\n'
    loaded, specs = load(
        project,
        "from zest import needs\nfrom zest_plugin_x import found\n\ndef t(f=needs(found)): pass\n",
        plugin,
        "sub",
    )
    (spec,) = specs.linked.values()
    forget()
    envelope = Runtime(str(project)).run(worker_item(project, spec, loaded))
    assert envelope.value is not None
    assert pickle.loads(envelope.value) == [project / "pyproject.toml", project / "root.toml"]


def test_a_source_the_zestfile_owns_runs_in_the_zestfiles_directory(project):
    (project / "root.toml").write_text("")
    (project / "sub").mkdir()
    (project / "sub" / "sub.toml").write_text("")
    loaded, specs = load(project, 'from zest import source\nfound = source("*.toml")\n', directory="sub")
    forget()
    envelope = Runtime(str(project)).run(worker_item(project, specs.public["found"], loaded))
    assert envelope.value is not None
    assert pickle.loads(envelope.value) == [project / "sub" / "sub.toml"]


def test_a_relative_path_in_a_result_is_absolute_where_it_is_read(project):
    loaded, specs = load(
        project,
        """
        from pathlib import Path, PurePath
        from zest import source

        @source
        def paths():
            return [Path("rel.txt"), PurePath("pure.txt"), Path("/abs.txt"), {"k": Path("deep/x")}]
        """,
        directory="sub",
    )
    forget()
    envelope = Runtime(str(project)).run(worker_item(project, specs.public["paths"], loaded))
    assert envelope.value is not None
    got = pickle.loads(envelope.value)
    assert got == [
        project / "sub" / "rel.txt",
        Path("pure.txt"),
        Path("/abs.txt"),
        {"k": project / "sub" / "deep" / "x"},
    ]
    assert type(got[1]).__name__ == "PurePosixPath"


# a shared source -----------------------------------------------------------------------------------------


class _Ask:
    def convert(self, task, name, raw):
        raise AssertionError

    def each(self, callback, assignment):
        raise AssertionError


def test_a_source_two_tasks_need_is_one_run(project):
    _, specs = load(
        project,
        """
        from zest import needs, source

        @source
        def settings(): return 1

        def a(s=needs(settings)): pass
        def b(s=needs(settings)): pass
        """,
    )
    table = {s.table_key: s for s in specs.public.values()}
    graph = Expander(table, {}, _Ask())([specs.public["a"].table_key, specs.public["b"].table_key])
    assert len([r for r in graph.runs.values() if table[r.task].kind == ir.Kind.SOURCE]) == 1
    assert len(graph.runs) == 3


def test_an_unnamed_source_two_tasks_need_is_one_run(project):
    _, specs = load(
        project,
        """
        from zest import needs, source

        shared = [source("a.toml")]

        def a(s=needs(shared[0])): pass
        def b(s=needs(shared[0])): pass
        """,
    )
    table = {s.table_key: s for s in (*specs.public.values(), *specs.linked.values())}
    graph = Expander(table, {}, _Ask())([specs.public["a"].table_key, specs.public["b"].table_key])
    assert len([r for r in graph.runs.values() if table[r.task].kind == ir.Kind.SOURCE]) == 1


def test_a_dependants_run_is_the_same_whether_its_source_is_named_or_not(project):
    """The identity of a source doesn't enter the identity of what depends on it: the same run of a task is the
    same run whether the source is named, unnamed or reached through the decorator form of `needs`."""
    _, named = load(
        project,
        "from zest import needs, source\n\n@source\ndef s(): pass\n\n@needs(s)\ndef t(): pass\n",
    )
    forget()
    _, unnamed = load(project, "from zest import needs, source\n\n@needs(source('a.toml'))\ndef t(): pass\n")
    ids = []
    for specs in (named, unnamed):
        table = {s.table_key: s for s in (*specs.public.values(), *specs.linked.values())}
        graph = Expander(table, {}, _Ask())([specs.public["t"].table_key])
        ids.append(graph.requested[0])
    assert ids[0] == ids[1]


# running only part of a graph ----------------------------------------------------------------------------


class _Executor:
    name = "fake"
    capacity = Capacity({"cpus": 1})

    def __init__(self):
        self.started = []
        self._ended = []

    def start(self, item, amounts):
        from zest.exec.executors.base import End, Handle

        self.started.append(item.run)
        handle = Handle(len(self.started), item)
        self._ended.append(
            End(handle, protocol.ResultEnvelope(item.run, protocol.Status.OK, value=pickle.dumps(item.run)))
        )
        return handle

    def poll(self, timeout):
        ended, self._ended = self._ended, []
        return ended


class _Planner:
    def plan(self, run_id, results, holding=False):
        return scheduler.Start()

    def claim(self, run_id, results):
        return None

    def demand(self, run_id):
        return Demand({"cpus": 1}, {})

    def typical_duration(self, run_id):
        return 0.0

    def item(self, run_id, results, start):
        return protocol.WorkItem("i", run_id, protocol.TaskRef("", ir.Locator("", "", ""), ()), "/nonexistent/log")


class _Growth:
    def fan_out(self, node, results):
        return {}

    def check_added(self, runs):
        return None

    def check_source(self, run_id, envelope):
        return None


class _Events:
    def finished(self, run_id, envelope):
        pass

    def started(self, run_id, terminal):
        pass

    def record(self, run_id, record):
        pass

    def failed(self, run_id, error):
        raise AssertionError(error)


def _parts():
    return _Planner(), _Growth(), _Events()


def _two_sources(project):
    _, specs = load(
        project,
        """
        from zest import needs, source

        @source
        def s1(): return 1

        @source
        def s2(): return 2

        def t(a=needs(s1), b=needs(s2)): pass
        """,
    )
    table = {s.table_key: s for s in specs.public.values()}
    expander = Expander(table, {}, _Ask())
    graph = expander([specs.public["t"].table_key])
    first, second = (run_id for run_id, r in graph.runs.items() if table[r.task].kind == ir.Kind.SOURCE)
    return table, expander, graph, first, second


def test_the_scheduler_runs_only_the_runs_it_is_given_and_not_the_ones_that_are_done(project):
    table, expander, graph, first, second = _two_sources(project)
    executor = _Executor()
    summary = scheduler.Scheduler(graph, table, expander, [executor], *_parts(), only={first}).run()  # ty: ignore[invalid-argument-type]
    assert executor.started == [first] and summary.status == {first: scheduler.RunStatus.DONE}
    executor = _Executor()
    done = {first: summary.results[first]}
    after = scheduler.Scheduler(graph, table, expander, [executor], *_parts(), done=done).run()  # ty: ignore[invalid-argument-type]
    assert second in executor.started and first not in executor.started and len(executor.started) == 2
    assert set(after.status.values()) == {scheduler.RunStatus.DONE}


def test_a_done_run_that_failed_stops_what_depends_on_it_without_being_reported_again(project):
    table, expander, graph, first, second = _two_sources(project)
    executor = _Executor()
    failed = {first: protocol.ResultEnvelope(first, protocol.Status.FAILED)}
    after = scheduler.Scheduler(graph, table, expander, [executor], *_parts(), keep_going=True, done=failed).run()  # ty: ignore[invalid-argument-type]
    assert executor.started == [second]
    assert after.status[first] == scheduler.RunStatus.FAILED
    (consumer,) = (r for r in graph.runs if r not in (first, second))
    assert after.status[consumer] == scheduler.RunStatus.NOT_RUN and after.cause[consumer] == first


def test_a_scheduler_given_some_runs_says_so_when_one_waits_for_another(project):
    table, expander, graph, first, second = _two_sources(project)
    (consumer,) = (r for r in graph.runs if r not in (first, second))
    with pytest.raises(ValueError, match="wasn't given"):
        scheduler.Scheduler(graph, table, expander, [_Executor()], *_parts(), only={consumer}).run()  # ty: ignore[invalid-argument-type]


def _scheduler(graph, table, expander, executor, **options):
    return scheduler.Scheduler(graph, table, expander, [executor], *_parts(), **options)


def test_a_scheduler_given_a_second_source_that_shares_a_dependency_with_a_done_one_runs_only_the_second(project):
    _, specs = load(
        project,
        """
        from zest import needs, source

        @source
        def cfg(): return 0

        @source
        def sa(c=needs(cfg)): return 1

        @source
        def sb(c=needs(cfg)): return 2

        def t(a=needs(sa), b=needs(sb)): pass
        """,
    )
    table = {s.table_key: s for s in specs.public.values()}
    expander = Expander(table, {}, _Ask())
    graph = expander([specs.public["t"].table_key])
    by_name = {table[r.task].name: run_id for run_id, r in graph.runs.items()}
    executor = _Executor()
    first = _scheduler(graph, table, expander, executor, only={by_name["cfg"], by_name["sa"]}).run()
    assert set(executor.started) == {by_name["cfg"], by_name["sa"]}
    executor = _Executor()
    done = {r: first.results[r] for r in (by_name["cfg"], by_name["sa"])}
    second = _scheduler(graph, table, expander, executor, only={by_name["sb"]}, done=done).run()
    assert executor.started == [by_name["sb"]]
    assert second.status[by_name["sb"]] == scheduler.RunStatus.DONE


def test_a_module_with_a_dot_in_its_name_binds_a_source_a_worker_can_find(project):
    package = project / "plugs"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "lint.py").write_text("from zest import source\n\ntools = source('a.toml')\nheld = [source('b.toml')]\n")
    sys.path.insert(0, str(project))
    try:
        loaded, specs = load(
            project,
            "from zest import needs\nfrom plugs.lint import tools, held\n\ndef t(a=needs(tools), b=needs(held[0])): pass\n",
        )
        named = {s.locator.name: s for s in specs.linked.values()}
        assert "plugs.lint:tools" in named
        assert loader.find(loaded, "plugs.lint:tools") is loaded.module.tools
        assert loader.find(loaded, "t.a") is loaded.module.tools
        assert loader.find(loaded, "t.b") is loaded.module.held[0]
        assert loader.find(loaded, "plugs.lint:nothing") is None
    finally:
        for name in [n for n in sys.modules if n == "plugs" or n.startswith("plugs.")]:
            del sys.modules[name]


def test_one_worker_keeps_apart_the_sources_of_two_zestfiles_that_share_a_link_path(project):
    (project / "a.toml").write_text("")
    (project / "sub").mkdir()
    (project / "sub" / "b.toml").write_text("")
    first, one = load(project, "from zest import needs, source\n\ndef lint(cfg=needs(source('a.toml'))): pass\n")
    second, two = load(
        project,
        "from zest import needs, source\n\ndef lint(cfg=needs(source('b.toml'))): pass\n",
        directory="sub",
    )
    (spec_one,) = one.linked.values()
    (spec_two,) = two.linked.values()
    assert spec_one.locator.name == spec_two.locator.name == "lint.cfg"
    forget()
    runtime = Runtime(str(project))
    results = {}
    for spec, loaded in ((spec_one, first), (spec_two, second)):
        envelope = runtime.run(worker_item(project, spec, loaded))
        assert envelope.status == protocol.Status.OK, envelope.error
        assert envelope.value is not None
        results[spec.locator.zestfile] = pickle.loads(envelope.value)
    assert results[first.path] == [project / "a.toml"]
    assert results[second.path] == [project / "sub" / "b.toml"]


def test_a_source_no_zestfile_owns_converts_its_parameters_with_its_own_hints(project):
    plugin = """
        from zest import source

        @source
        def s(n: int):
            return n
    """
    loaded, _ = load(
        project,
        """
        from zest import needs, parameter
        from zest_plugin_x import s

        @parameter
        def n(raw: str) -> str:
            return "definition:" + raw

        def t(v=needs(s)): pass
        """,
        plugin,
    )
    from zest.frontend import values

    source_decl = loader.find(loaded, "zest_plugin_x:s")
    assert source_decl is not None
    slot = next(p for p in values.slots(loaded, source_decl) if p.name == "n")
    assert slot.shared is None and type(slot.converter).__name__ == "IntType"


OUT_TEMPLATES = """
    from zest import Out, source

    configs = source("**/*.sv")

    def synth(top: str = "t", *, out: Out = "build/{top}/"):
        pass

    def sim(seed: int = 1, *, out: Out = "out/seed_{seed}/{hash}/"):
        pass

    def fixed(*, out: Out = "reports/"):
        pass

    def plain(*, out: Out):
        pass
"""


def test_the_output_locations_of_a_zestfile_come_from_its_out_templates(project):
    loaded, _ = load(project, OUT_TEMPLATES)
    root = str(project)
    assert set(loader.output_locations(loaded.module, "zest-out")) == {
        f"{root}/zest-out",
        f"{root}/build/*",
        f"{root}/out/seed_*/*",
        f"{root}/reports",
    }
    assert loader.output_locations(None, "zest-out") == ()


def test_a_double_star_source_skips_the_template_directories_of_its_zestfile(project, monkeypatch):
    for name in ["rtl/a.sv", "build/x/gen.sv", "out/seed_1/ab/s.sv", "reports/r.sv", "other/o.sv", "build/top.sv"]:
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("")
    loaded, _ = load(project, OUT_TEMPLATES)
    monkeypatch.chdir(project)
    found = loaded.bound["configs"]()
    assert sorted(p.relative_to(project).as_posix() for p in found) == ["build/top.sv", "other/o.sv", "rtl/a.sv"]


def test_a_source_that_no_zestfile_owns_skips_only_zest_out(project, monkeypatch):
    for name in ["rtl/a.sv", "build/x/gen.sv", "zest-out/t/z.sv"]:
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("")
    monkeypatch.chdir(project)
    found = decl.source("**/*.sv")()
    assert sorted(p.relative_to(project).as_posix() for p in found) == ["build/x/gen.sv", "rtl/a.sv"]


def test_the_exclude_error_shows_how_to_write_the_list():
    with pytest.raises(TypeError, match=r'pass a list, such as `exclude=\["vendor/\*\*"\]`'):
        decl.source("*.sv", exclude="vendor/**")


def test_a_source_whose_owner_isnt_loaded_is_an_internal_error(project):
    with pytest.raises(RuntimeError, match="isn't loaded"):
        loader.owner_locations("zest.zestfiles.nobody", "zest-out")


def test_the_owner_locations_of_a_loaded_zestfile_are_its_output_locations(project):
    loaded, _ = load(project, OUT_TEMPLATES)
    assert loader.owner_locations(loaded.module_name, "zest-out") == loader.output_locations(loaded.module, "zest-out")
    assert loader.owner_locations(None, "zest-out") == ()
