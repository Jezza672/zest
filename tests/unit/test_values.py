"""Resolving parameter values for requested tasks (wiki Architecture §3)."""

import sys
import textwrap
from pathlib import Path

import pytest

from zest.core import ir, locations
from zest.core.errors import UsageError
from zest.frontend import importhook, loader, lower, values
from zest.frontend.types import MISSING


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


def load(root, text, sub=None):
    directory = root / sub if sub else root
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "Zestfile.py"
    path.write_text(textwrap.dedent(text))
    return loader.load(str(root), str(path))


def requests(loaded, *names):
    specs = lower.lower(loaded).public
    return [values.Request(specs[n], loaded, loaded.tasks[n]) for n in names]


def resolve(loaded, names, given=(), passthrough=(), cwd="/cwd", **kw):
    if isinstance(names, str):
        names = [names]
    return values.resolve(requests(loaded, *names), list(given), list(passthrough), cwd, **kw)


def by_name(resolved):
    return {v.name: v for v in resolved.values}


ZESTFILE = textwrap.dedent("""
    from pathlib import Path
    from typing import Literal
    from zest import Interactive, Out, Unkeyed, needs, parameter

    def dep():
        return 1

    @parameter(choices=lambda: ["soc", "alu", "fpu", "cpu", "dsp"])
    def top(name: str = "soc") -> str:
        '''Top-level module.'''
        return name.upper()

    @parameter
    def board(name: Literal["small", "large"] = "small"):
        '''Target board.'''
        return {"board": name}

    def synth(top, width: int = 32, srcs: list[Path] | None = None, jobs: Unkeyed[int] = 8,
              board=None, d=needs(dep), *, out: Out):
        '''Synthesise.'''

    def sim(seed: int, gui: Interactive = False, *args: str):
        pass

    small = synth.bind(width=8)
""")


def test_values_come_from_the_command_line_then_the_default(project):
    loaded = load(project, ZESTFILE)
    [run] = resolve(loaded, "synth", [("width", "16")])
    got = by_name(run)
    assert got["width"].typed == 16 and got["width"].origin == values.Origin.COMMAND_LINE
    assert got["width"].raw == "16"
    assert got["jobs"].typed == 8 and got["jobs"].origin == values.Origin.DEFAULT


def test_a_parameter_definition_converts_and_its_function_gives_the_value(project):
    loaded = load(project, ZESTFILE)
    [run] = resolve(loaded, "synth", [("top", "alu")])
    got = by_name(run)
    assert got["top"].typed == "ALU"
    assert got["top"].encoded.tag.startswith("param:zest.zestfiles.")
    assert got["top"].encoded.text == "alu"
    [default] = resolve(loaded, "synth")
    assert by_name(default)["top"].typed == "SOC"


def test_a_value_outside_the_choices_is_refused_with_a_suggestion(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError) as caught:
        resolve(loaded, "synth", [("top", "alo")])
    assert "Did you mean `alu`" in str(caught.value)
    assert "soc|alu|fpu|… (5)" in str(caught.value)


def test_literal_in_a_parameter_definition_suggests(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError, match="Did you mean `large`"):
        resolve(loaded, "synth", [("board", "larg")])


def test_an_unknown_name_gets_a_suggestion(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError) as caught:
        resolve(loaded, "synth", [("widht", "1")])
    assert str(caught.value) == "nothing in this invocation takes `widht`. Did you mean `width`?"


def test_an_unknown_name_without_a_close_match_lists_what_can_be_set(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError, match="the parameters you can set are:.*`width`"):
        resolve(loaded, "synth", [("zzzzzz", "1")])


def test_a_bad_value_names_the_parameter_and_the_task(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError, match="can't use `x` for `width` of `synth`"):
        resolve(loaded, "synth", [("width", "x")])


@pytest.mark.parametrize(
    ("key", "reason"),
    [("d", "dependency"), ("out", "output directory"), ("args", "after `--`")],
)
def test_parameters_that_cant_take_a_value_say_why(project, key, reason):
    loaded = load(project, ZESTFILE + "\ndef collect(*args): pass\n")
    names = ["synth", "collect"] if key == "args" else "synth"
    with pytest.raises(UsageError, match=reason):
        resolve(loaded, names, [(key, "1")])


def test_a_bound_parameter_cant_be_set_and_has_the_bound_value(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError, match="fixed by `bind`"):
        resolve(loaded, "small", [("width", "16")])
    [run] = resolve(loaded, "small")
    assert by_name(run)["width"].typed == 8 and by_name(run)["width"].origin == values.Origin.BOUND


def test_a_value_given_to_a_task_that_has_a_bound_parameter_still_reaches_the_others(
    project,
):
    loaded = load(project, ZESTFILE)
    synth, small = resolve(loaded, ["synth", "small"], [("width", "16")])
    assert by_name(synth)["width"].typed == 16
    assert by_name(small)["width"].typed == 8


def test_bind_of_an_unknown_parameter_is_an_error(project):
    loaded = load(project, "def a(width: int = 1): pass\nb = a.bind(widht=2)\n")
    with pytest.raises(UsageError, match="Did you mean `width`"):
        lower.lower(loaded)


def test_a_missing_required_value_is_an_error_naming_it(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError, match="`sim` needs a value for `seed`. Pass it as `seed=<int>`"):
        resolve(loaded, "sim")


def test_a_missing_required_value_is_reported_for_help(project):
    loaded = load(project, ZESTFILE)
    [run] = resolve(loaded, "sim", allow_missing=True)
    assert run.missing() == ["seed"]


def test_path_values_are_taken_against_the_directory_zest_ran_in(project):
    loaded = load(project, ZESTFILE)
    [run] = resolve(loaded, "synth", [("srcs", "a.sv,b/c.sv")], cwd="/run/here")
    assert by_name(run)["srcs"].typed == [
        Path("/run/here/a.sv"),
        Path("/run/here/b/c.sv"),
    ]


def test_a_path_default_is_taken_against_the_zestfile(project):
    loaded = load(
        project,
        "from pathlib import Path\ndef t(p: Path = Path('flows/x.cfg')): pass\n",
        "sub",
    )
    [run] = resolve(loaded, "t", cwd="/elsewhere")
    assert by_name(run)["p"].typed == project / "sub" / "flows" / "x.cfg"
    assert by_name(run)["p"].encoded.text == str(project / "sub" / "flows" / "x.cfg")


def test_a_prefix_beats_an_unprefixed_value_for_that_task(project):
    loaded = load(project, "def a(w: int = 1): pass\ndef b(w: int = 1): pass\n")
    a, b = resolve(loaded, ["a", "b"], [("w", "5"), ("a.w", "7")])
    assert by_name(a)["w"].typed == 7
    assert by_name(b)["w"].typed == 5


def test_a_prefix_that_names_nothing_is_an_error(project):
    loaded = load(project, "def a(w: int = 1): pass\n")
    with pytest.raises(UsageError, match="nothing in this invocation is called `zzz`"):
        resolve(loaded, "a", [("zzz.w", "5")])


def test_the_last_value_given_wins(project):
    loaded = load(project, "def a(w: int = 1): pass\n")
    [run] = resolve(loaded, "a", [("w", "5"), ("w", "6")])
    assert by_name(run)["w"].typed == 6


def test_arguments_after_dashes_go_to_the_star_args_parameter(project):
    loaded = load(project, ZESTFILE)
    [run] = resolve(loaded, "sim", [("seed", "1")], ["--verbose", "x"])
    assert run.args == ("--verbose", "x")
    assert values.args_names(run) == ["args"]


def test_arguments_after_dashes_with_no_star_args_task_are_an_error(project):
    loaded = load(project, ZESTFILE)
    with pytest.raises(UsageError, match="takes arguments after `--`"):
        resolve(loaded, "synth", passthrough=["x"])


def test_an_exception_from_a_parameter_function_fails_with_its_message(project):
    loaded = load(
        project,
        """
        from zest import parameter
        @parameter
        def board(name: str = "x"):
            raise ValueError(f"{name} isn't available on this machine")
        def t(board): pass
        """,
    )
    with pytest.raises(UsageError, match="x isn't available on this machine"):
        resolve(loaded, "t")


def test_a_parameter_function_runs_with_the_zestfiles_directory(project):
    loaded = load(
        project,
        """
        import os
        from zest import parameter
        @parameter
        def where(name: str = "x"):
            return os.getcwd()
        def t(where): pass
        """,
        "sub",
    )
    [run] = resolve(loaded, "t", cwd="/elsewhere")
    assert by_name(run)["where"].typed == str((project / "sub").resolve())


def test_a_parameter_function_is_called_once_per_distinct_argument(project):
    loaded = load(
        project,
        """
        from zest import parameter
        calls = []
        @parameter
        def board(name: str = "x"):
            calls.append(name)
            return name
        def a(board): pass
        def b(board): pass
        """,
    )
    resolve(loaded, ["a", "b"])
    assert loaded.module.calls == ["x"]


def test_a_type_with_no_parameter_definition_is_an_error_only_when_given(project):
    loaded = load(project, "class B: pass\ndef t(b: B = None): pass\n")
    [run] = resolve(loaded, "t")
    assert by_name(run)["b"].origin == values.Origin.DEFAULT
    with pytest.raises(UsageError, match="@parameter"):
        resolve(loaded, "t", [("b", "x")])


def test_a_default_with_no_encoding_is_left_to_the_task(project):
    loaded = load(project, "class B: pass\ndef t(b=B()): pass\n")
    [run] = resolve(loaded, "t")
    got = by_name(run)["b"]
    assert got.typed is MISSING and got.encoded.tag == "unencodable:B"


def test_a_default_with_no_encoding_is_keyed_by_its_pickle(project):
    source = "class B:\n    def __init__(self, n): self.n = n\ndef t(b=B({n})): pass\n"
    one, again, two = (by_name(resolve(load(project, source.format(n=n)), "t")[0])["b"].encoded for n in (1, 1, 2))
    assert one.data and one == again
    assert one.data != two.data


def test_a_default_that_cant_be_pickled_has_no_bytes_to_key_by(project):
    loaded = load(project, "def t(b=lambda: 1): pass\n")
    [run] = resolve(loaded, "t")
    assert by_name(run)["b"].encoded.data == b""


def test_two_zestfiles_defining_a_parameter_differently_warn(project):
    root = load(
        project,
        "from zest import parameter\n@parameter\ndef width(n: int = 8) -> int:\n    return n\ndef a(width): pass\n",
    )
    lib = load(
        project,
        "from zest import parameter\n@parameter\ndef width(n: str = '8') -> str:\n    return n\ndef b(width): pass\n",
        "lib",
    )
    warned = []
    values.resolve(
        requests(root, "a") + requests(lib, "b"),
        [("width", "4")],
        [],
        "/cwd",
        warn=warned.append,
    )
    assert len(warned) == 1 and "width" in warned[0]
    root_run, lib_run = values.resolve(requests(root, "a") + requests(lib, "b"), [("width", "4")], [], "/cwd")
    assert by_name(root_run)["width"].typed == 4
    assert by_name(lib_run)["width"].typed == "4"


def test_the_same_definition_in_two_zestfiles_doesnt_warn(project):
    text = "from zest import parameter\n@parameter\ndef width(n: int = 8) -> int:\n    return n\ndef a(width): pass\n"
    root = load(project, text)
    lib = load(project, text.replace("def a", "def b"), "lib")
    warned = []
    values.resolve(requests(root, "a") + requests(lib, "b"), [], [], "/cwd", warn=warned.append)
    assert warned == []


# Lowering and locations


def test_lowering_records_roles_defaults_and_flags(project):
    loaded = load(project, ZESTFILE)
    slots = {p.name: p for p in lower.lower(loaded).public["synth"].params}
    assert (
        slots["width"].role == ir.Role.VALUE
        and slots["width"].default is not None
        and slots["width"].default.text == "32"
        and slots["width"].settable
    )
    assert slots["jobs"].keyed is False
    assert slots["d"].role == ir.Role.NEEDS and not slots["d"].settable
    assert slots["out"].role == ir.Role.OUT and not slots["out"].settable
    assert slots["top"].shared and slots["top"].type_ref.endswith("::top")
    assert lower.lower(loaded).public["sim"].params[-1].role == ir.Role.ARGS
    small = {p.name: p for p in lower.lower(loaded).public["small"].params}
    assert (
        small["width"].fixed
        and not small["width"].settable
        and small["width"].default is not None
        and small["width"].default.text == "8"
    )


def test_an_alias_is_a_task_of_its_own_whose_runs_are_runs_of_the_original(project):
    loaded = load(project, ZESTFILE)
    specs = lower.lower(loaded).public
    assert specs["small"].name == "small"
    assert specs["small"].id == specs["synth"].id
    assert specs["small"].full_path == specs["synth"].full_path


def location(loaded, name, given=()):
    [run] = resolve(loaded, name, given, allow_missing=True)
    template = next((s.template for s in run.slots if s.role == ir.Role.OUT), None)
    return locations.run_location(
        loaded.directory,
        run.request.spec.full_path.rpartition(":")[2],
        template,
        run.assignment(),
        run.keyed(),
    )


def test_the_location_ignores_unkeyed_values_and_follows_the_others(project):
    loaded = load(project, ZESTFILE)
    base = location(loaded, "synth")
    assert location(loaded, "synth", [("jobs", "64")]) == base
    assert location(loaded, "synth", [("width", "16")]) != base
    assert base.startswith((str(project.resolve()) + "/zest-out/synth/", str(project) + "/zest-out/synth/"))


def test_an_alias_shares_the_directory_of_the_original_with_the_same_values(project):
    loaded = load(project, ZESTFILE)
    assert location(loaded, "small") == location(loaded, "synth", [("width", "8")])


def test_a_template_location_uses_parameter_values(project):
    loaded = load(
        project,
        "from zest import Out\ndef sim(seed: int, cfg: str = 'a', *, out: Out = '.build/seed_{seed}/{hash}/'): pass\n",
    )
    where = location(loaded, "sim", [("seed", "3")])
    assert "/.build/seed_3/" in where
    assert location(loaded, "sim", [("seed", "3"), ("cfg", "b")]) != where


# Help and listing rows


def test_help_rows_say_where_each_value_came_from(project):
    loaded = load(project, ZESTFILE)
    [run] = resolve(loaded, "synth", [("width", "16")])
    rows = {r.name: r for r in values.help_rows(run)}
    assert rows["width"].status == "from command line: 16"
    assert rows["jobs"].status == "default 8"
    assert rows["top"].shown == "soc|alu|fpu|… (5)"
    assert rows["top"].doc == "Top-level module."
    assert rows["width"].shown == "<int>"
    assert "d" not in rows and "out" not in rows


def test_help_rows_show_required_and_bound_values(project):
    loaded = load(project, ZESTFILE)
    [run] = resolve(loaded, "sim", allow_missing=True)
    assert {r.name: r.status for r in values.help_rows(run)}["seed"] == "required"
    [small] = resolve(loaded, "small")
    assert {r.name: r.status for r in values.help_rows(small)}["width"] == "fixed by bind: 8"


def test_shared_rows_list_the_definitions_with_their_defaults(project):
    loaded = load(project, ZESTFILE)
    rows = {r.name: r for r in values.shared_rows(loaded)}
    assert rows["top"] == values.Row("top", "soc|alu|fpu|… (5)", "Top-level module.", "default soc")
    assert rows["board"].shown == "small|large"


def test_completion_data_lists_choices_and_paths(project):
    loaded = load(project, ZESTFILE)
    found = {c.name: c for c in values.completable(loaded, loaded.tasks["synth"])}
    assert found["top"].choices == ["soc", "alu", "fpu", "cpu", "dsp"]
    assert found["srcs"].is_path and found["srcs"].choices is None
    assert "d" not in found and "out" not in found


def _width_zestfile(argument: str, returned: str, default: str) -> str:
    return (
        "from zest import parameter\n@parameter\n"
        f"def width(n: {argument} = {default}) -> {returned}:\n    return n\n"
        "def a(width): pass\n"
    )


@pytest.mark.parametrize(
    ("argument", "returned", "default"),
    [("str", "int", "'8'"), ("int", "str", "8")],
)
def test_a_difference_in_either_type_warns(project, argument, returned, default):
    root = load(project, _width_zestfile("int", "int", "8"))
    lib = load(
        project,
        _width_zestfile(argument, returned, default).replace("def a", "def b"),
        "lib",
    )
    warned = []
    values.resolve(requests(root, "a") + requests(lib, "b"), [], [], "/cwd", warn=warned.append)
    assert len(warned) == 1 and "width" in warned[0]


def test_the_directory_of_a_template_ignores_unkeyed_values(project):
    loaded = load(
        project,
        "from zest import Out, Unkeyed\n"
        "def t(seed: int = 1, jobs: Unkeyed[int] = 8, *, out: Out = 'x/{hash}/'): pass\n",
    )
    assert location(loaded, "t", [("jobs", "4")]) == location(loaded, "t", [("jobs", "64")])
    assert location(loaded, "t", [("seed", "2")]) != location(loaded, "t")


class Opaque:
    def __init__(self, n):
        self.n = n


def test_a_bound_value_with_no_encoding_is_an_error_naming_the_parameter(project):
    loaded = load(project, "def show(cfg=None): pass\n")
    decl = loaded.tasks["show"]
    alias = decl.bind(cfg=Opaque(1))
    loaded.tasks["alias"] = alias
    with pytest.raises(UsageError, match=r"`cfg` of `show`.*@parameter"):
        lower.lower(loaded)


def test_a_value_fixed_by_a_link_with_no_encoding_is_an_error(project):
    loaded = load(project, "def show(cfg=None): pass\n")
    request = values.Request(lower.lower(loaded).public["show"], loaded, loaded.tasks["show"], {"cfg": Opaque(1)})
    with pytest.raises(UsageError, match=r"`cfg` of `show`.*@parameter"):
        values.resolve([request], [], [], "/cwd")


def test_reconvert_uses_the_values_a_link_fixed(project):
    loaded = load(project, "def show(n: int = 1): pass\n")
    decl = loaded.tasks["show"]
    assert values.reconvert(loaded, decl, "n", None, "/cwd") == 1
    assert values.reconvert(loaded, decl, "n", None, "/cwd", {"n": 3}) == 3
