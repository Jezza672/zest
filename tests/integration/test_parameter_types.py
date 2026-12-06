"""How a parameter's type hint decides how its command-line value is read.

Covers docs/Zestfiles.md "## Types": every row of the table, and the use of `Literal` and
`Enum` choices for tab completion, `--help` and "did you mean" errors.
"""

import re
import textwrap

import pytest


def _write_show(project, signature: str, preamble: str = "") -> None:
    """Write a Zestfile whose one task, `show(<signature>)`, records what `value` it received."""
    project.zestfile(
        "from enum import Enum\n"
        "from pathlib import Path\n"
        "from typing import Literal\n"
        "from zest_testing import record\n"
        f"{textwrap.dedent(preamble)}\n"
        f"def show({signature}):\n"
        "    record('show', value_repr=repr(value), value_type=type(value).__name__)\n"
    )


def _received(project, *args: str) -> dict:
    """Run `zest show ARGS...`, check it succeeded, and return what `show` recorded."""
    r = project.zest("show", *args)
    assert r.ok, r
    [event] = project.events("show")
    return event


def _rejected(project, *args: str) -> str:
    """Run `zest show ARGS...`, check it failed without running `show`, and return its output."""
    r = project.zest("show", *args)
    assert not r.ok, r
    assert project.count("show") == 0
    return r.output


def _suggests(output: str, word: str) -> bool:
    """Whether `output` contains a "did you mean `word`" suggestion (with or without `key=`)."""
    return re.search(rf"did you mean\W+(?:[\w.]+=)?{re.escape(word)}\b", output, re.IGNORECASE) is not None


def _param_line(output: str, name: str) -> str:
    """The line of `--help` output that describes the parameter `name`."""
    for line in output.splitlines():
        if re.match(rf"\s*{re.escape(name)}\b", line):
            return line
    raise AssertionError(f"no line for parameter {name!r} in:\n{output}")


def _complete(project, *words: str, cwd=None) -> set[str]:
    """Tab-completion candidates for `zest WORDS...`, where the last word is the one being completed.

    ASSUMPTION: the doc doesn't say how the completion script gets candidates from Zest. We
    assume the script runs `zest __complete WORD...` with the words typed after `zest` (the last
    one possibly empty), and Zest prints one candidate per line, optionally followed by a tab and
    a description. `__complete` can't clash with a task, because names starting with `_` aren't
    tasks. A candidate for a `key=value` word may be printed with or without `key=`, so both
    forms are returned.
    """
    r = project.zest("__complete", *words, cwd=cwd)
    assert r.ok, r
    found = set()
    for line in r.out.splitlines():
        word = line.split("\t", 1)[0].strip()
        if word:
            found.add(word)
            if "=" in word:
                found.add(word.split("=", 1)[1])
    return found


def test_the_type_hint_decides_how_a_value_is_read(project):
    """ "The type hint decides how a value is read from the command line" """
    project.zestfile("""
        from zest_testing import record

        def show(as_text: str, as_number: int):
            record("show", as_text=as_text, as_number=as_number)
    """)
    r = project.zest("show", "as_text=42", "as_number=42")
    assert r.ok, r
    [event] = project.events("show")
    assert event["as_text"] == "42"
    assert event["as_number"] == 42


class TestStr:
    """ "| `str` | any text |" """

    @pytest.mark.parametrize(
        "text",
        [
            "hello",
            "hello world",
            "007",
            "1,2,3",
            "none",
            "true",
            "a=b",
            "héllo",
        ],
    )
    def test_any_text(self, project, text):
        # ASSUMPTION: `key=value` splits at the first `=`, so `value=a=b` gives "a=b".
        _write_show(project, "value: str")
        event = _received(project, f"value={text}")
        assert event["value_type"] == "str"
        assert event["value_repr"] == repr(text)


class TestNumbers:
    """ "| `int`, `float` | numbers |" """

    @pytest.mark.parametrize("raw, expected", [("42", 42), ("-7", -7), ("0", 0)])
    def test_int(self, project, raw, expected):
        _write_show(project, "value: int")
        event = _received(project, f"value={raw}")
        assert event["value_type"] == "int"
        assert event["value_repr"] == repr(expected)

    @pytest.mark.parametrize("raw, expected", [("2.5", 2.5), ("-0.25", -0.25), ("3", 3.0)])
    def test_float(self, project, raw, expected):
        # ASSUMPTION: a whole number is a valid float, e.g. `value=3` gives 3.0.
        _write_show(project, "value: float")
        event = _received(project, f"value={raw}")
        assert event["value_type"] == "float"
        assert event["value_repr"] == repr(expected)

    @pytest.mark.parametrize(
        "annotation, raw",
        [
            ("int", "abc"),
            ("int", "2.5"),  # ASSUMPTION: an int isn't silently truncated from a float.
            ("float", "abc"),
        ],
    )
    def test_rejects_non_numbers(self, project, annotation, raw):
        _write_show(project, f"value: {annotation}")
        output = _rejected(project, f"value={raw}")
        assert "value" in output


class TestBool:
    """ "| `bool` | `true`/`false`, `yes`/`no`, `on`/`off`, `1`/`0` |" """

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("true", True),
            ("false", False),
            ("yes", True),
            ("no", False),
            ("on", True),
            ("off", False),
            ("1", True),
            ("0", False),
        ],
    )
    def test_spellings(self, project, raw, expected):
        _write_show(project, "value: bool")
        event = _received(project, f"value={raw}")
        assert event["value_type"] == "bool"
        assert event["value_repr"] == repr(expected)

    def test_rejects_other_text(self, project):
        _write_show(project, "value: bool")
        output = _rejected(project, "value=maybe")
        assert "maybe" in output


class TestPath:
    """ "| `Path` | a path, relative to the directory you ran `zest` from |" """

    ZESTFILE = """
        from pathlib import Path
        from zest_testing import record

        def show(value: Path):
            record("show", value_type=type(value).__name__, is_path=isinstance(value, Path),
                   content=value.read_text())
    """

    def _write(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("data.txt", "top-level data")
        project.write("sub/data.txt", "data in sub")

    def test_relative_to_the_directory_zest_was_run_from(self, project):
        self._write(project)
        r = project.zest("show", "value=data.txt", cwd="sub")
        assert r.ok, r
        [event] = project.events("show")
        assert event["is_path"] is True
        assert event["content"] == "data in sub"

    def test_from_the_zestfile_directory(self, project):
        self._write(project)
        r = project.zest("show", "value=sub/data.txt")
        assert r.ok, r
        assert project.events("show")[0]["content"] == "data in sub"

    def test_absolute_path(self, project):
        self._write(project)
        r = project.zest("show", f"value={project.path('data.txt')}", cwd="sub")
        assert r.ok, r
        assert project.events("show")[0]["content"] == "top-level data"


CORNER = """
    class Corner(Enum):
        typical = "tt"
        worst = "ss"
"""


class TestLiteral:
    """ "| `Literal["a", "b"]` | one of the listed values |" """

    @pytest.mark.parametrize("choice", ["a", "b"])
    def test_accepts_a_listed_value(self, project, choice):
        _write_show(project, 'value: Literal["a", "b"]')
        event = _received(project, f"value={choice}")
        assert event["value_repr"] == repr(choice)

    def test_rejects_an_unlisted_value(self, project):
        _write_show(project, 'value: Literal["a", "b"]')
        output = _rejected(project, "value=c")
        assert "value" in output


class TestEnum:
    """ "| an `Enum` | the name of a member |" """

    def test_accepts_a_member_name(self, project):
        _write_show(project, "value: Corner", preamble=CORNER)
        event = _received(project, "value=worst")
        assert event["value_type"] == "Corner"
        assert "Corner.worst" in event["value_repr"]

    def test_rejects_an_unknown_name(self, project):
        _write_show(project, "value: Corner", preamble=CORNER)
        output = _rejected(project, "value=best")
        assert "best" in output

    def test_rejects_a_member_value(self, project):
        # ASSUMPTION: only names are accepted; a member's value ("ss") isn't an alternative.
        _write_show(project, "value: Corner", preamble=CORNER)
        _rejected(project, "value=ss")


class TestList:
    """ "| `list[X]` | comma-separated values: `seeds=1,2,3` |" """

    def test_doc_example(self, project):
        project.zestfile("""
            from zest_testing import record

            def regress(seeds: list[int]):
                record("regress", seeds=seeds, types=[type(s).__name__ for s in seeds])
        """)
        r = project.zest("regress", "seeds=1,2,3")
        assert r.ok, r
        [event] = project.events("regress")
        assert event["seeds"] == [1, 2, 3]
        assert event["types"] == ["int", "int", "int"]

    @pytest.mark.parametrize(
        "annotation, raw, expected",
        [
            ("list[str]", "alu,uart", ["alu", "uart"]),
            ("list[int]", "5", [5]),
            ("list[float]", "0.5,2", [0.5, 2.0]),
        ],
    )
    def test_comma_separated_values_of_the_item_type(self, project, annotation, raw, expected):
        _write_show(project, f"value: {annotation}")
        event = _received(project, f"value={raw}")
        assert event["value_type"] == "list"
        assert event["value_repr"] == repr(expected)

    def test_each_item_is_converted(self, project):
        _write_show(project, "value: list[int]")
        output = _rejected(project, "value=1,x,3")
        assert "x" in output


class TestOptional:
    """ "| `X | None` | `none`, or an `X` |" """

    def test_none(self, project):
        _write_show(project, "value: int | None = 5")
        event = _received(project, "value=none")
        assert event["value_repr"] == "None"

    def test_an_x(self, project):
        _write_show(project, "value: int | None = None")
        event = _received(project, "value=7")
        assert event["value_type"] == "int"
        assert event["value_repr"] == "7"

    def test_none_for_an_optional_str(self, project):
        # ASSUMPTION: `none` means None even when X is str.
        _write_show(project, 'value: str | None = "soc"')
        event = _received(project, "value=none")
        assert event["value_repr"] == "None"

    def test_rejects_something_that_is_neither(self, project):
        _write_show(project, "value: int | None = None")
        _rejected(project, "value=abc")


class TestUnion:
    """ "| `X | Y` | tried in order |" """

    @pytest.mark.parametrize(
        "annotation, raw, expected",
        [
            ("int | str", "5", 5),
            ("int | str", "abc", "abc"),
            ("str | int", "5", "5"),
            ("int | float", "2", 2),
            ("int | float", "2.5", 2.5),
        ],
    )
    def test_tried_in_order(self, project, annotation, raw, expected):
        _write_show(project, f"value: {annotation}")
        event = _received(project, f"value={raw}")
        assert event["value_type"] == type(expected).__name__
        assert event["value_repr"] == repr(expected)

    def test_rejects_a_value_that_fits_neither(self, project):
        _write_show(project, "value: int | float")
        _rejected(project, "value=abc")


class TestOtherTypes:
    """ "| anything else | needs a `@parameter` to convert it |" """

    def test_without_a_parameter_definition_it_is_an_error(self, project):
        # ASSUMPTION: the error comes when the task is invoked with a value for it.
        _write_show(
            project,
            "value: Board = None",
            preamble="""
            class Board:
                def __init__(self, name):
                    self.name = name
        """,
        )
        output = _rejected(project, "value=small")
        assert "`value`" in output and "@parameter" in output
        assert project.zest("show").ok


class TestChoices:
    """ "Zest uses the choices from `Literal` and `Enum` for tab completion, `--help`, and "did you
    mean" errors." """

    ZESTFILE = """
        from enum import Enum
        from typing import Literal
        from zest_testing import record

        class Corner(Enum):
            typical = "tt"
            worst = "ss"

        def sim(mode: Literal["fast", "slow", "thorough"] = "fast", corner: Corner = Corner.typical):
            \"\"\"Simulate.\"\"\"
            record("sim", mode=mode, corner=corner.name)
    """

    def test_literal_choices_in_tab_completion(self, project):
        project.zestfile(self.ZESTFILE)
        assert {"fast", "slow", "thorough"} <= _complete(project, "sim", "mode=")
        narrowed = _complete(project, "sim", "mode=sl")
        assert "slow" in narrowed
        assert "fast" not in narrowed

    def test_enum_choices_in_tab_completion(self, project):
        project.zestfile(self.ZESTFILE)
        found = _complete(project, "sim", "corner=")
        assert {"typical", "worst"} <= found
        assert "ss" not in found

    def test_literal_choices_in_help(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "--help")
        assert r.ok, r
        line = _param_line(r.output, "mode")
        assert all(choice in line for choice in ["fast", "slow", "thorough"]), r

    def test_enum_choices_in_help(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "--help")
        assert r.ok, r
        line = _param_line(r.output, "corner")
        assert "typical" in line and "worst" in line, r

    def test_literal_did_you_mean(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "mode=sloe")
        assert not r.ok, r
        assert _suggests(r.output, "slow"), r
        assert project.count("sim") == 0

    def test_enum_did_you_mean(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sim", "corner=wrost")
        assert not r.ok, r
        assert _suggests(r.output, "worst"), r
        assert project.count("sim") == 0
