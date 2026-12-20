"""Includes and their names, presets, `zest.local.toml`, prefixes and the output locations of included Zestfiles."""

import os
import sys
import textwrap

import pytest

from zest.core import ir
from zest.core.errors import UsageError
from zest.core.expand import Expander
from zest.frontend import declarations, importhook, loader
from zest.session import loading
from zest.surfaces import args as argmod


@pytest.fixture(autouse=True)
def no_zest_environment(monkeypatch):
    """Keeps the developer's ZEST_* variables out of the settings these tests read."""
    for name in [n for n in os.environ if n.startswith("ZEST_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    yield tmp_path
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()
    importhook._State.executed.clear()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))


def load(root, *argv, cwd=None):
    args = argmod.parse(list(argv))
    project = loading.locate_project(args, str(cwd or root))
    return loading.load(project, args, loading.project_settings(project, args)), args


def graph_of(zestfiles, args):
    """Expand the requested tasks, as `graphing.expand_graph` does before it evaluates anything."""
    wanted = zestfiles.wanted(args.tasks)
    expander = Expander(zestfiles.specs, dict(args.values), zestfiles.callbacks)
    return expander([spec.table_key for _, spec in wanted])


def values_of(graph, zestfiles, task):
    """The value text of each run of `task`, by parameter name."""
    return [{n: e.text for n, e in run.own} for run in graph.runs.values() if zestfiles.specs[run.task].name == task]


CMODEL = "def build(top: str = 'cm'):\n    pass\n"


# includes and their names ----------------------------------------------------------------------------------------


def test_a_name_bound_to_an_include_names_its_tasks_with_a_dot(root):
    write(root / "Zestfile.py", "from zest import include\n\ncmodel = include('cmodel')\n\ndef top():\n    pass\n")
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root)
    assert list(zestfiles.default_specs()) == ["top", "cmodel.build"]


def test_an_attribute_of_an_include_bound_to_a_name_is_that_task_under_the_name(root):
    write(root / "Zestfile.py", "from zest import include\n\ncbuild = include('cmodel').build\n")
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root)
    assert list(zestfiles.default_specs()) == ["cbuild"]
    (spec,) = zestfiles.default_specs().values()
    assert spec.full_path == f"{root}/cmodel/Zestfile.py:build"


def test_the_same_task_under_two_names_is_one_task(root):
    write(
        root / "Zestfile.py",
        "from zest import include\n\ncmodel = include('cmodel')\nbuild = include('cmodel').build\n",
    )
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root)
    specs = zestfiles.default_specs()
    assert set(specs) == {"cmodel.build", "build"}
    assert specs["build"].table_key == specs["cmodel.build"].table_key
    assert len([s for s in zestfiles.specs.values() if s.id == specs["build"].id]) == 1


def test_nested_includes_are_named_outer_inner_build(root):
    write(root / "Zestfile.py", "from zest import include\n\nouter = include('outer')\n")
    write(root / "outer" / "Zestfile.py", "from zest import include\n\ninner = include('inner')\n")
    write(root / "outer" / "inner" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root)
    assert list(zestfiles.default_specs()) == ["outer.inner.build"]
    assert zestfiles.typed_name(zestfiles.default_specs()["outer.inner.build"]) == "outer.inner.build"


def test_an_include_path_can_go_up_and_have_odd_names(root):
    write(root / "app" / "Zestfile.py", "from zest import include\n\nshared = include('../my-lib.v2')\n")
    write(root / "my-lib.v2" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root, cwd=root / "app")
    assert list(zestfiles.default_specs()) == ["shared.build"]


def test_an_include_of_a_missing_zestfile_names_the_path(root):
    write(root / "Zestfile.py", "from zest import include\n\nlib = include('nowhere')\n")
    with pytest.raises(UsageError, match="no Zestfile at `nowhere`"):
        load(root)


def test_a_task_the_included_zestfile_lacks_is_an_error_with_a_suggestion(root):
    write(root / "Zestfile.py", "from zest import include\n\nbuild = include('cmodel').buil\n")
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    with pytest.raises(UsageError, match="Did you mean `build`"):
        load(root)


def test_zestfiles_that_include_each_other_are_refused(root):
    write(root / "Zestfile.py", "from zest import include\n\nb = include('b')\n")
    write(root / "b" / "Zestfile.py", "from zest import include\n\na = include('..')\n")
    with pytest.raises(UsageError, match="include each other"):
        load(root)


def test_include_outside_the_top_level_of_a_zestfile_is_refused():
    with pytest.raises(UsageError, match="top level of a Zestfile"):
        loader.include("x")


def test_included_zestfiles_are_loaded_and_know_who_includes_them(root):
    write(root / "Zestfile.py", "from zest import include\n\nouter = include('outer')\n")
    write(root / "outer" / "Zestfile.py", "from zest import include\n\ninner = include('inner')\n")
    write(root / "outer" / "inner" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root)
    assert set(zestfiles.files) == {str(root / p / "Zestfile.py") for p in (".", "outer", "outer/inner")}
    assert zestfiles.pools.limit(str(root / "outer" / "inner" / "Zestfile.py"), "x") is None


def test_a_task_of_an_included_zestfile_can_be_depended_on(root):
    write(
        root / "Zestfile.py",
        "from zest import include, needs\n\ncmodel = include('cmodel')\n\ndef sim(model=needs(cmodel.build)):\n    pass\n",
    )
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, args = load(root, "sim")
    graph = graph_of(zestfiles, args)
    assert sorted(zestfiles.specs[r.task].name for r in graph.runs.values()) == ["cmodel.build", "sim"]


def test_a_name_that_starts_with_an_underscore_isnt_a_task_of_an_included_zestfile(root):
    write(root / "Zestfile.py", "from zest import include\n\nx = include('cmodel')._helper\n")
    write(root / "cmodel" / "Zestfile.py", "def _helper():\n    pass\n")
    with pytest.raises(UsageError, match="_helper"):
        load(root)


def test_by_path_loads_only_that_zestfile_and_what_it_includes(root):
    write(root / "cores" / "cpu" / "Zestfile.py", CMODEL)
    write(root / "Zestfile.py", "def top():\n    pass\n")
    zestfiles, args = load(root, "cores/cpu:build")
    assert [spec.name for spec in zestfiles.specs_for(args.tasks)] == ["build"]
    assert zestfiles.typed_name(zestfiles.specs_for(args.tasks)[0]) == "cores/cpu:build"


# prefixes --------------------------------------------------------------------------------------------------------


SIM = """
    from zest import include, needs

    cmodel = include('cmodel')

    def sim(top: str = 'soc', model=needs(cmodel.build)):
        pass
"""


def test_a_prefix_naming_an_included_zestfile_reaches_only_its_tasks(root):
    write(root / "Zestfile.py", SIM)
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, args = load(root, "sim", "cmodel.top=model")
    graph = graph_of(zestfiles, args)
    assert values_of(graph, zestfiles, "cmodel.build") == [{"top": "model"}]
    assert values_of(graph, zestfiles, "sim") == [{"top": "soc"}]


def test_a_prefix_naming_a_task_beats_one_naming_its_zestfile(root):
    write(root / "Zestfile.py", SIM)
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, args = load(root, "sim", "cmodel.top=zestfile", "cmodel.build.top=task")
    graph = graph_of(zestfiles, args)
    assert values_of(graph, zestfiles, "cmodel.build") == [{"top": "task"}]


def test_a_prefix_beats_an_unprefixed_value(root):
    write(root / "Zestfile.py", SIM)
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, args = load(root, "sim", "top=chip", "cmodel.top=model")
    graph = graph_of(zestfiles, args)
    assert values_of(graph, zestfiles, "cmodel.build") == [{"top": "model"}]
    assert values_of(graph, zestfiles, "sim") == [{"top": "chip"}]


def test_a_prefix_that_names_nothing_is_an_error_with_a_suggestion(root):
    write(root / "Zestfile.py", SIM)
    write(root / "cmodel" / "Zestfile.py", CMODEL)
    zestfiles, args = load(root, "sim", "cmodl.top=model")
    with pytest.raises(UsageError, match="nothing in this invocation is called `cmodl`.*Did you mean `cmodel`"):
        graph_of(zestfiles, args)


def test_a_prefix_that_names_nothing_without_a_close_name(root):
    write(root / "Zestfile.py", "def sim(top: str = 'soc'):\n    pass\n")
    zestfiles, args = load(root, "sim", "zzz.top=model")
    with pytest.raises(UsageError, match="nothing in this invocation is called `zzz`"):
        graph_of(zestfiles, args)


def test_task_prefixes_are_the_task_name_then_its_zestfiles_name():
    spec = ir.TaskSpec("i", "p", ir.Locator("z", "m", "build"), ir.Kind.TASK, ir.Flag(0), "outer.inner.build")
    assert spec.prefixes == ("outer.inner.build", "outer.inner")
    assert spec._replace(name="build").prefixes == ("build",)


# presets and zest.local.toml -------------------------------------------------------------------------------------


SYNTH = """
    from zest import presets

    presets(small=dict(width=8, depth=4), large=dict(width=64))

    def synth(width: int = 32, depth: int = 16, jobs: int = 1):
        pass
"""


def synth_values(root, *argv):
    zestfiles, args = load(root, "synth", *argv)
    (found,) = values_of(graph_of(zestfiles, args), zestfiles, "synth")
    return found


def test_the_code_default_is_last(root):
    write(root / "Zestfile.py", SYNTH)
    assert synth_values(root) == {"width": "32", "depth": "16", "jobs": "1"}


def test_local_toml_beats_the_code_default(root):
    write(root / "Zestfile.py", SYNTH)
    write(root / "zest.local.toml", "width = 24\njobs = 16\n")
    assert synth_values(root) == {"width": "24", "depth": "16", "jobs": "16"}


def test_a_preset_beats_local_toml_and_leaves_what_it_doesnt_set(root):
    write(root / "Zestfile.py", SYNTH)
    write(root / "zest.local.toml", "width = 24\ndepth = 2\njobs = 16\n")
    assert synth_values(root, "--preset", "small") == {"width": "8", "depth": "4", "jobs": "16"}


def test_the_command_line_beats_the_preset(root):
    write(root / "Zestfile.py", SYNTH)
    assert synth_values(root, "--preset=small", "width=16") == {"width": "16", "depth": "4", "jobs": "1"}


def test_the_tool_zest_table_of_local_toml_is_not_a_parameter_default(root):
    write(root / "Zestfile.py", SYNTH)
    write(root / "zest.local.toml", "[tool.zest]\ncpus = 3\nwidth = 5\n")
    assert synth_values(root)["width"] == "32"


def test_local_toml_text_is_read_with_the_parameters_type(root):
    write(root / "Zestfile.py", SYNTH)
    write(root / "zest.local.toml", 'width = "24"\n')
    assert synth_values(root)["width"] == "24"


def test_local_toml_is_read_next_to_each_zestfile(root):
    write(
        root / "Zestfile.py", "from zest import include\n\nlib = include('lib')\n\ndef top(width: int = 1):\n    pass\n"
    )
    write(root / "lib" / "Zestfile.py", "def build(width: int = 1):\n    pass\n")
    write(root / "zest.local.toml", "width = 10\n")
    write(root / "lib" / "zest.local.toml", "width = 30\n")
    write(root / "lib" / "sub" / "zest.local.toml", "width = 40\n")
    zestfiles, args = load(root, "top", "lib.build")
    graph = graph_of(zestfiles, args)
    assert values_of(graph, zestfiles, "top") == [{"width": "10"}]
    assert values_of(graph, zestfiles, "lib.build") == [{"width": "30"}]


def test_a_preset_value_reaches_the_tasks_of_an_included_zestfile_like_a_command_line_value(root):
    write(
        root / "Zestfile.py",
        "from zest import include, presets\n\npresets(small=dict(width=8))\n\nlib = include('lib')\n\n"
        "def top(width: int = 1):\n    pass\n",
    )
    write(root / "lib" / "Zestfile.py", "def build(width: int = 1):\n    pass\n")
    zestfiles, args = load(root, "top", "lib.build", "--preset", "small")
    graph = graph_of(zestfiles, args)
    assert values_of(graph, zestfiles, "top") == [{"width": "8"}]
    assert values_of(graph, zestfiles, "lib.build") == [{"width": "8"}]


def test_a_preset_value_reaches_a_dependency_in_an_included_zestfile(root):
    write(
        root / "Zestfile.py",
        "from zest import include, needs, presets\n\npresets(small=dict(width=8))\n\nlib = include('lib')\n\n"
        "def top(dep=needs(lib.build)):\n    pass\n",
    )
    write(root / "lib" / "Zestfile.py", "def build(width: int = 1):\n    pass\n")
    zestfiles, args = load(root, "top", "--preset", "small")
    assert values_of(graph_of(zestfiles, args), zestfiles, "lib.build") == [{"width": "8"}]


def test_a_zestfile_that_declares_the_preset_takes_its_own_values_for_its_tasks(root):
    write(
        root / "Zestfile.py",
        "from zest import include, presets\n\npresets(small=dict(width=8))\n\nlib = include('lib')\n",
    )
    write(
        root / "lib" / "Zestfile.py",
        "from zest import presets\n\npresets(small=dict(width=4))\n\ndef build(width: int = 1):\n    pass\n",
    )
    zestfiles, args = load(root, "lib.build", "--preset", "small")
    assert values_of(graph_of(zestfiles, args), zestfiles, "lib.build") == [{"width": "4"}]


def test_each_zestfile_converts_a_preset_value_with_its_own_type(root):
    write(
        root / "Zestfile.py",
        "from zest import include, needs, presets\n\npresets(small=dict(width='8'))\n\nlib = include('lib')\n\n"
        "def top(dep=needs(lib.build)):\n    pass\n",
    )
    write(root / "lib" / "Zestfile.py", "def build(width: int = 1):\n    pass\n")
    zestfiles, args = load(root, "top", "--preset", "small")
    graph = graph_of(zestfiles, args)
    (lib_run,) = [r for r in graph.runs.values() if zestfiles.specs[r.task].name == "lib.build"]
    assert dict(lib_run.own)["width"].tag == "int"


def test_a_preset_key_that_only_a_dependency_takes_is_accepted(root):
    write(
        root / "Zestfile.py",
        "from zest import include, needs, presets\n\npresets(small=dict(depth=2))\n\nlib = include('lib')\n\n"
        "def top(dep=needs(lib.build)):\n    pass\n",
    )
    write(root / "lib" / "Zestfile.py", "def build(depth: int = 1):\n    pass\n")
    zestfiles, args = load(root, "top", "--preset", "small")
    assert values_of(graph_of(zestfiles, args), zestfiles, "lib.build") == [{"depth": "2"}]


def test_a_preset_key_that_no_requested_task_or_dependency_takes_is_an_error(root):
    write(
        root / "Zestfile.py",
        "from zest import include, presets\n\npresets(small=dict(depth=2))\n\nlib = include('lib')\n\n"
        "def top():\n    pass\n",
    )
    write(root / "lib" / "Zestfile.py", "def build(depth: int = 1):\n    pass\n")
    with pytest.raises(UsageError, match="sets `depth`, which no task in this invocation takes"):
        load(root, "top", "--preset", "small")


def test_a_preset_value_that_isnt_text_is_checked_against_the_parameters_type(root):
    write(
        root / "Zestfile.py",
        "from typing import Literal\nfrom zest import presets\n\npresets(small=dict(mode=3))\n\n"
        "def synth(mode: Literal['a', 'b'] = 'a'):\n    pass\n",
    )
    with pytest.raises(UsageError, match="can't use `3` for `mode` from preset `small`"):
        load(root, "synth", "--preset", "small")


def test_a_local_toml_value_that_isnt_text_is_checked_against_the_parameters_type(root):
    write(
        root / "Zestfile.py",
        "from typing import Literal\n\ndef synth(mode: Literal['a', 'b'] = 'a'):\n    pass\n",
    )
    write(root / "zest.local.toml", "mode = 3\n")
    with pytest.raises(UsageError, match="can't use `3` for `mode` from zest.local.toml"):
        load(root, "synth")


def test_a_value_that_isnt_text_and_fits_the_type_is_accepted(root):
    write(
        root / "Zestfile.py",
        "from zest import presets\n\npresets(small=dict(width=8, ratio=2, on=True, names=['a', 'b']))\n\n"
        "def synth(width: int = 1, ratio: float = 1.0, on: bool = False, names: list[str] = []):\n    pass\n",
    )
    zestfiles, args = load(root, "synth", "--preset", "small")
    (found,) = values_of(graph_of(zestfiles, args), zestfiles, "synth")
    assert found["width"] == "8"


BOUND_LIB = "def show(width: int = 1):\n    pass\n"
SHARED_ROOT = """
    from zest import include, needs, parameter

    lib = include('lib')

    @parameter
    def width(n: int = 8) -> str:
        return f'root-{n}'

    def top(width, dep=needs(lib.show)):
        pass

    small = top.bind(width=2)
"""


def test_a_bound_value_of_a_shared_parameter_reaches_a_dependency_that_reads_it_with_its_own_type(root):
    write(root / "Zestfile.py", SHARED_ROOT)
    write(root / "lib" / "Zestfile.py", BOUND_LIB)
    zestfiles, args = load(root, "small")
    graph = graph_of(zestfiles, args)
    (lib_run,) = [r for r in graph.runs.values() if zestfiles.specs[r.task].name == "lib.show"]
    assert dict(lib_run.own)["width"].tag == "int"
    assert dict(lib_run.own)["width"].text == "2"


def test_the_default_of_a_shared_parameter_doesnt_reach_a_dependency_in_another_zestfile(root):
    write(root / "Zestfile.py", SHARED_ROOT)
    write(root / "lib" / "Zestfile.py", BOUND_LIB)
    zestfiles, args = load(root, "top")
    assert values_of(graph_of(zestfiles, args), zestfiles, "lib.show") == [{"width": "1"}]


def test_a_preset_value_of_a_shared_parameter_is_read_by_each_zestfiles_own_definition(root):
    top = textwrap.dedent(SHARED_ROOT).replace("import include,", "import presets, include,")
    write(root / "Zestfile.py", top + "\npresets(big=dict(width=64))\n")
    write(root / "lib" / "Zestfile.py", BOUND_LIB)
    zestfiles, args = load(root, "top", "--preset", "big")
    graph = graph_of(zestfiles, args)
    (lib_run,) = [r for r in graph.runs.values() if zestfiles.specs[r.task].name == "lib.show"]
    assert dict(lib_run.own)["width"].text == "64"
    assert dict(lib_run.own)["width"].tag == "int"


def test_a_link_to_a_task_of_an_include_that_isnt_bound_to_a_name_is_expanded(root):
    write(
        root / "Zestfile.py",
        "from zest import include, needs\n\ndef top(dep=needs(include('lib').show)):\n    pass\n",
    )
    write(root / "lib" / "Zestfile.py", BOUND_LIB)
    zestfiles, args = load(root, "top")
    graph = graph_of(zestfiles, args)
    assert values_of(graph, zestfiles, "show") == [{"width": "1"}]


def test_a_preset_value_replaces_a_sweep(root):
    write(
        root / "Zestfile.py",
        "from zest import each, presets\n\npresets(one=dict(seed=3))\n\ndef sim(seed: int = each(range(4))):\n    pass\n",
    )
    zestfiles, args = load(root, "sim", "--preset", "one")
    assert values_of(graph_of(zestfiles, args), zestfiles, "sim") == [{"seed": "3"}]
    zestfiles, args = load(root, "sim")
    assert len(values_of(graph_of(zestfiles, args), zestfiles, "sim")) == 4


def test_an_unknown_preset_lists_the_known_ones(root):
    write(root / "Zestfile.py", SYNTH)
    with pytest.raises(
        UsageError, match=r"(?s)no Zestfile defines the preset `smal`. Did you mean `small`.*`large`, `small`"
    ):
        load(root, "synth", "--preset", "smal")


def test_a_preset_that_sets_an_unknown_parameter_is_an_error(root):
    write(
        root / "Zestfile.py",
        "from zest import presets\n\npresets(small=dict(wdth=8))\n\ndef synth(width: int = 32):\n    pass\n",
    )
    with pytest.raises(UsageError, match="sets `wdth`, which no task in this invocation takes. Did you mean `width`"):
        load(root, "synth", "--preset", "small")


def test_a_preset_value_that_isnt_the_parameters_type_is_an_error(root):
    write(
        root / "Zestfile.py",
        "from zest import presets\n\npresets(small=dict(width='wide'))\n\ndef synth(width: int = 32):\n    pass\n",
    )
    with pytest.raises(UsageError, match="can't use `wide` for `width` from preset `small`"):
        load(root, "synth", "--preset", "small")


def test_presets_wants_mappings():
    with pytest.raises(TypeError, match="mapping from parameter names to values"):
        declarations.presets(small=8)  # ty: ignore[invalid-argument-type]


# output locations ------------------------------------------------------------------------------------------------


def test_a_static_source_skips_the_output_locations_of_the_zestfiles_its_zestfile_includes(root):
    write(
        root / "Zestfile.py",
        "from zest import include, source\n\nlib = include('lib')\nrtl = source('**/*.sv')\n",
    )
    write(
        root / "lib" / "Zestfile.py",
        "from zest import Out\n\ndef gen(*, out: Out = 'build/{top}/'):\n    pass\n\ndef _hidden(*, out: Out = '_x/'):\n    pass\n",
    )
    zestfiles, _ = load(root)
    module = zestfiles.files[str(root / "Zestfile.py")].module
    found = set(loader.output_locations(module, "zest-out"))
    assert str(root / "zest-out") in found
    assert str(root / "lib" / "zest-out") in found
    assert any(location.startswith(str(root / "lib" / "build")) for location in found)
    assert not any(str(root / "lib" / "_x") in location for location in found)


def test_the_output_dir_setting_is_a_location_next_to_each_zestfile(root, monkeypatch):
    write(root / "pyproject.toml", '[tool.zest]\noutput-dir = "built"\n')
    write(root / "Zestfile.py", "from zest import include\n\nlib = include('lib')\n")
    write(root / "lib" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root)
    module = zestfiles.files[str(root / "Zestfile.py")].module
    assert set(loader.output_locations(module, "built")) == {str(root / "built"), str(root / "lib" / "built")}
    monkeypatch.chdir(root)
    assert loader.output_locations(None, "built") == (str(root / "built"),)


def test_an_absolute_output_dir_gets_each_zestfiles_path_beneath_it(root, tmp_path_factory):
    target = tmp_path_factory.mktemp("elsewhere")
    write(root / "pyproject.toml", f'[tool.zest]\noutput-dir = "{target}"\n')
    write(root / "Zestfile.py", "from zest import include\n\nlib = include('lib')\n")
    write(root / "lib" / "Zestfile.py", CMODEL)
    zestfiles, _ = load(root)
    module = zestfiles.files[str(root / "Zestfile.py")].module
    assert set(loader.output_locations(module, str(target))) == {str(target), os.path.join(str(target), "lib")}


def test_the_output_locations_of_a_source_no_zestfile_owns_are_next_to_the_project_root_wherever_zest_runs(
    root, monkeypatch
):
    write(root / "Zestfile.py", "def t():\n    pass\n")
    write(root / "sub" / "Zestfile.py", "def u():\n    pass\n")
    load(root)
    monkeypatch.chdir(root / "sub")
    assert loader.output_locations(None, "built") == (str(root / "built"),)
    assert importhook.installed_root() == str(root)
