"""Reading parameters and converting command-line text (architecture.md §3)."""

import enum
import subprocess
import sys
from pathlib import Path
from typing import Literal, Optional, Union

import pytest

from zest.core import ir
from zest.frontend import callbacks, types
from zest.frontend.declarations import Interactive, Out, Scratch, Unkeyed, needs
from zest.frontend.types import ConvertError, converter_for

BASE = "/base/dir"


def convert(hint, text):
    return converter_for(hint).convert(text, BASE)


class Mode(enum.Enum):
    slow = 1
    fast = 2


def test_str_takes_any_text():
    assert convert(str, "a=b, c") == "a=b, c"
    assert convert(str, "none") == "none"


def test_int_and_float():
    assert convert(int, "-7") == -7
    assert convert(float, "2.5") == 2.5
    assert convert(float, "3") == 3.0
    for bad in ("2.5", "x", "", "1_0", "1e3"):
        with pytest.raises(ConvertError):
            convert(int, bad)
    with pytest.raises(ConvertError):
        convert(float, "abc")


@pytest.mark.parametrize("text", ["true", "yes", "on", "1", "TRUE", "Yes"])
def test_bool_true_spellings(text):
    assert convert(bool, text) is True


@pytest.mark.parametrize("text", ["false", "no", "off", "0", "False"])
def test_bool_false_spellings(text):
    assert convert(bool, text) is False


def test_bool_rejects_other_text():
    for bad in ("maybe", "y", "t", "", "2"):
        with pytest.raises(ConvertError, match="true/false"):
            convert(bool, bad)


def test_path_is_taken_against_the_given_directory():
    assert convert(Path, "a/b") == Path("/base/dir/a/b")
    assert convert(Path, "../x") == Path("/base/x")
    assert convert(Path, "/abs/p") == Path("/abs/p")


def test_literal_accepts_listed_values_and_suggests():
    hint = Literal["slow", "fast"]
    assert convert(hint, "fast") == "fast"
    with pytest.raises(ConvertError) as caught:
        convert(hint, "slo")
    assert caught.value.choices == ["slow", "fast"]
    assert types.closest("slo", caught.value.choices) == ["slow"]


def test_literal_of_numbers_gives_the_number():
    assert convert(Literal[1, 2], "2") == 2


def test_enum_takes_member_names_only():
    assert convert(Mode, "slow") is Mode.slow
    with pytest.raises(ConvertError):
        convert(Mode, "1")
    assert converter_for(Mode).choices() == ["slow", "fast"]


def test_list_is_comma_separated_and_converts_each_item():
    assert convert(list[int], "1,2,3") == [1, 2, 3]
    assert convert(list[str], "a") == ["a"]
    assert convert(list[int], "") == []
    with pytest.raises(ConvertError):
        convert(list[int], "1,x")


def test_optional_takes_none_or_the_type():
    assert convert(int | None, "none") is None
    assert convert(int | None, "5") == 5
    assert convert(Optional[int], "NONE") is None  # noqa: UP045 -- the spelling is what's tested
    assert convert(str | None, "none") is None
    assert convert(None | int, "none") is None


def test_union_is_tried_in_order():
    assert convert(int | str, "5") == 5
    assert convert(int | str, "abc") == "abc"
    assert convert(str | int, "5") == "5"
    assert convert(int | float, "2") == 2
    assert convert(int | float, "2.5") == 2.5
    assert convert(Union[int, float], "2.5") == 2.5  # noqa: UP007 -- the spelling is what's tested


def test_union_with_nothing_matching_is_an_error():
    with pytest.raises(ConvertError):
        convert(int | float, "x")


def test_an_unsupported_type_says_it_needs_a_parameter():
    class Board:
        pass

    with pytest.raises(ConvertError, match="@parameter"):
        convert(Board, "x")


def test_a_string_hint_is_evaluated():
    assert converter_for("int").convert("4", BASE) == 4


def test_the_type_refs_name_the_types():
    assert converter_for(int).ref == "int"
    assert converter_for(list[int]).ref == "list[int]"
    assert converter_for(int | None).ref == "int | None"
    assert converter_for(Literal["a", "b"]).ref == "Literal['a', 'b']"
    assert converter_for(Mode).ref.endswith(".Mode")


def test_closest_gives_did_you_mean_candidates():
    assert types.closest("widht", ["width", "depth", "top"]) == ["width"]
    assert types.closest("zzzz", ["width", "depth"]) == []


# Choice display


def test_few_choices_are_all_shown():
    assert callbacks.show_choices(["small", "large"]) == "small|large"
    assert callbacks.show_choices(["a", "b", "c", "d"]) == "a|b|c|d"


def test_many_choices_show_the_first_few_and_a_count():
    names = [f"m{i}" for i in range(42)]
    assert callbacks.show_choices(names) == "m0|m1|m2|… (42)"


# Reading functions


def test_parameters_come_from_the_code_object():
    def task(a, b: int = 2, *args: str, c: str = "x", d, **kw):
        pass

    found = types.read_parameters(task)
    assert [(p.name, p.kind) for p in found] == [
        ("a", "positional"),
        ("b", "positional"),
        ("c", "keyword"),
        ("d", "keyword"),
        ("args", "varargs"),
    ]
    assert found[0].default is types.MISSING
    assert found[1].default == 2 and found[1].hint is int
    assert found[2].default == "x"
    assert found[3].default is types.MISSING


def test_roles_come_from_annotations_and_defaults():
    def dep():
        pass

    def task(
        top: str,
        jobs: Unkeyed[int] = 8,  # ty: ignore[invalid-type-form]
        gui: Interactive = False,  # ty: ignore[invalid-type-form]
        d=needs(dep),  # noqa: B008 -- the way a Zestfile declares a dependency
        *args: str,
        out: Out = "x/{top}",  # ty: ignore[invalid-type-form]
        tmp: Scratch,  # ty: ignore[invalid-type-form]
    ):
        pass

    by_name = {i.name: i for i in types.classify(task)}
    assert by_name["top"].role == ir.VALUE and by_name["top"].keyed
    assert by_name["jobs"].role == ir.VALUE and not by_name["jobs"].keyed
    assert by_name["jobs"].converter.ref == "int"
    assert (
        by_name["gui"].role == ir.INTERACTIVE and by_name["gui"].converter.ref == "bool"
    )
    assert by_name["d"].role == ir.NEEDS
    assert by_name["args"].role == ir.ARGS
    assert by_name["out"].role == ir.OUT and by_name["out"].template == "x/{top}"
    assert by_name["tmp"].role == ir.SCRATCH


def test_roles_are_found_in_string_annotations():
    source = (
        "from __future__ import annotations\n"
        "from zest import Interactive, Out, Scratch, Unkeyed\n"
        "def t(a: Unkeyed[int] = 1, g: Interactive = False, b: Unkeyed = 2, *, out: Out, tmp: Scratch): pass\n"
    )
    namespace: dict = {"__name__": "t"}
    exec(source, namespace)  # noqa: S102 -- a Zestfile written as text
    by_name = {i.name: i for i in types.classify(namespace["t"])}
    assert not by_name["a"].keyed and by_name["a"].converter.ref == "int"
    assert by_name["g"].role == ir.INTERACTIVE and by_name["g"].converter.ref == "bool"
    assert not by_name["b"].keyed
    assert by_name["out"].role == ir.OUT
    assert by_name["tmp"].role == ir.SCRATCH


def test_a_string_annotation_that_cant_be_evaluated_is_an_unsupported_type():
    namespace: dict = {"__name__": "t"}
    exec("def t(a: 'Nope' = None): pass", namespace)  # noqa: S102 -- a Zestfile written as text
    [info] = types.classify(namespace["t"])
    assert isinstance(info.converter, types.UnsupportedType)


def test_call_task_passes_args_after_positional_parameters():
    def task(a, b=2, *args, c=3):
        return (a, b, args, c)

    assert types.call_task(task, {"a": 1, "c": 4}, ("x", "y")) == (1, 2, ("x", "y"), 4)
    assert types.call_task(task, {"a": 1, "b": 5}) == (1, 5, (), 3)


def test_reading_annotations_doesnt_import_the_heavy_modules():
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from zest.frontend import types\n"
        "def t(a: int, b: list[Path] | None = None, *, c: str = 'x'): pass\n"
        "types.classify(t)\n"
        "bad = [m for m in ('inspect', 'dataclasses', 'annotationlib', 'ast') if m in sys.modules]\n"
        "print(bad)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"
