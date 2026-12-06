"""Shared parameters defined with `@parameter`.

Covers docs/Zestfiles.md "## Shared parameters: `@parameter`": converting the raw value, which
tasks receive it, the docstring, `choices=`, scope per Zestfile, and the warning for
conflicting definitions.
"""

import re


def _suggests(output: str, word: str) -> bool:
    """Whether `output` contains a "did you mean `word`" suggestion (with or without `key=`)."""
    return re.search(rf"did you mean\W+(?:[\w.]+=)?{re.escape(word)}\b", output, re.IGNORECASE) is not None


def _param_line(output: str, name: str) -> str:
    """The line of `zest` or `--help` output that describes the parameter `name`."""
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


# The doc's `board` example, with a Board class standing in for the project's own type.
BOARD = """
    from dataclasses import dataclass
    from typing import Literal
    from zest import parameter
    from zest_testing import record

    @dataclass
    class Board:
        name: str
        pins: int

    BOARDS = {"small": Board("small", 16), "large": Board("large", 256)}

    @parameter
    def board(name: Literal["small", "large"] = "small") -> Board:
        \"\"\"Target board.\"\"\"
        record("board-parameter", name=name, name_type=type(name).__name__)
        return BOARDS[name]

    def place(board: Board):
        \"\"\"Place the design.\"\"\"
        record("place", board_type=type(board).__name__, name=board.name, pins=board.pins)

    def route(board: Board):
        \"\"\"Route the design.\"\"\"
        record("route", board_type=type(board).__name__, name=board.name, pins=board.pins)
"""


class TestConversion:
    """ "The function takes one argument, which Zest reads from the command line using that argument's
    type hint and default. Whatever the function returns is the value that tasks receive." """

    def test_task_receives_the_returned_value(self, project):
        project.zestfile(BOARD)
        r = project.zest("place", "board=large")
        assert r.ok, r
        [event] = project.events("place")
        assert event["board_type"] == "Board"
        assert (event["name"], event["pins"]) == ("large", 256)

    def test_default_is_used_when_no_value_is_given(self, project):
        project.zestfile(BOARD)
        r = project.zest("place")
        assert r.ok, r
        assert project.events("place")[0]["name"] == "small"
        assert project.events("board-parameter")[0]["name"] == "small"

    def test_argument_is_read_with_its_type(self, project):
        """ "Zest reads [the argument] from the command line using that argument's type hint and default."
        Here the hint is `int`, so the function receives an int."""
        project.zestfile("""
            from zest import parameter
            from zest_testing import record

            @parameter
            def depth(n: int = 4) -> str:
                \"\"\"Pipeline depth.\"\"\"
                record("depth-parameter", n=n, n_type=type(n).__name__)
                return "stage" * n

            def build(depth: str):
                record("build", depth=depth)
        """)
        r = project.zest("build", "depth=3")
        assert r.ok, r
        [event] = project.events("depth-parameter")
        assert (event["n"], event["n_type"]) == (3, "int")
        assert project.events("build")[0]["depth"] == "stagestagestage"

    def test_argument_type_rejects_a_bad_value(self, project):
        project.zestfile(BOARD)
        r = project.zest("place", "board=lareg")
        assert not r.ok, r
        assert _suggests(r.output, "large"), r
        assert project.count("place") == 0

    def test_an_exception_from_the_function_is_reported(self, project):
        # ASSUMPTION: an exception raised by the @parameter function fails the invocation with
        # its message, like any other value that can't be converted, and no task runs.
        project.zestfile("""
            from typing import Literal
            from zest import parameter
            from zest_testing import record

            @parameter
            def board(name: Literal["small", "large"] = "small") -> str:
                \"\"\"Target board.\"\"\"
                if name == "large":
                    raise ValueError(f"{name} isn't available on this machine")
                return name

            def place(board: str):
                record("place", board=board)
        """)
        r = project.zest("place", "board=large")
        assert not r.ok, r
        assert "large isn't available on this machine" in r.output
        assert project.count("place") == 0


def test_every_task_in_the_zestfile_gets_the_value(project):
    """ "Every task in the same Zestfile that has a parameter called `board` gets this value." """
    project.zestfile(BOARD)
    r = project.zest("place", "route", "board=large")
    assert r.ok, r
    for task in ["place", "route"]:
        [event] = project.events(task)
        assert event["board_type"] == "Board"
        assert event["name"] == "large"


class TestDocstring:
    """ "The docstring is shown by `zest` and by `--help`." """

    def test_shown_by_zest(self, project):
        project.zestfile(BOARD)
        r = project.zest()
        assert r.ok, r
        assert "Target board" in _param_line(r.output, "board"), r

    def test_shown_by_help(self, project):
        project.zestfile(BOARD)
        r = project.zest("place", "--help")
        assert r.ok, r
        assert "Target board" in _param_line(r.output, "board"), r


class TestChoicesFunction:
    """ "Some choices can't be listed in a `Literal` because they depend on the project's
    contents. For those, give `@parameter` a function that lists them" """

    ZESTFILE = """
        from zest import parameter
        from zest_testing import record

        def _list_top_modules():
            return ["alu", "soc", "uart"]

        @parameter(choices=lambda: _list_top_modules())
        def top(name: str = "soc") -> str:
            \"\"\"Top-level module.\"\"\"
            return name

        def synth(top: str):
            \"\"\"Synthesise `top`.\"\"\"
            record("synth", top=top)
    """

    def test_a_listed_choice_is_accepted(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("synth", "top=uart")
        assert r.ok, r
        assert project.events("synth")[0]["top"] == "uart"

    def test_choices_in_tab_completion(self, project):
        project.zestfile(self.ZESTFILE)
        assert {"alu", "soc", "uart"} <= _complete(project, "synth", "top=")
        narrowed = _complete(project, "synth", "top=u")
        assert "uart" in narrowed
        assert "alu" not in narrowed

    def test_choices_in_help(self, project):
        """ "These choices are used like those of a `Literal`: in ... the listings from `zest` and `--help`.\""""
        project.zestfile(self.ZESTFILE)
        r = project.zest("synth", "--help")
        assert r.ok, r
        line = _param_line(r.output, "top")
        assert all(choice in line for choice in ["alu", "soc", "uart"]), r

    def test_choices_in_the_task_list(self, project):
        """ "These choices are used like those of a `Literal`: in ... the listings from `zest`\""""
        project.zestfile(self.ZESTFILE)
        r = project.zest()
        assert r.ok, r
        line = _param_line(r.output, "top")
        assert all(choice in line for choice in ["alu", "soc", "uart"]), r

    MANY = """
        from zest import parameter

        def _list_top_modules():
            return ["soc", "alu", "fpu"] + [f"mod{i:02d}" for i in range(39)]

        @parameter(choices=lambda: _list_top_modules())
        def top(name: str = "soc") -> str:
            \"\"\"Top-level module.\"\"\"
            return name

        def synth(top: str):
            \"\"\"Synthesise `top`.\"\"\"
    """

    def test_many_choices_show_the_first_few_and_a_count(self, project):
        """ "When there are many, listings show the first few and a count.\""""
        project.zestfile(self.MANY)
        for args in ([], ["synth", "--help"]):
            r = project.zest(*args)
            assert r.ok, r
            line = _param_line(r.output, "top")
            assert "soc" in line, line
            assert "42" in line, line
            assert "mod38" not in line, line  # not every choice is listed

    def test_every_choice_is_still_accepted_and_completed(self, project):
        """ "When there are many, listings show the first few and a count.\" - the listing is shortened, the choices aren't."""
        project.zestfile(self.MANY)
        r = project.zest("synth", "top=mod38")
        assert r.ok, r
        assert "mod38" in _complete(project, "synth", "top=mod3")

    def test_did_you_mean(self, project):
        # ASSUMPTION: a value that isn't one of the listed choices is rejected, as for `Literal`.
        project.zestfile(self.ZESTFILE)
        r = project.zest("synth", "top=uatr")
        assert not r.ok, r
        assert _suggests(r.output, "uart"), r
        assert project.count("synth") == 0


class TestScope:
    """ "A `@parameter` applies to the tasks of the Zestfile that defines it. The raw value given on
    the command line is shared by name across the whole invocation, and each Zestfile's definition
    converts it for that Zestfile's own tasks." """

    ROOT = """
        from zest import include, needs, parameter
        from zest_testing import record

        lib = include("lib")

        @parameter
        def width(n: int = 8) -> str:
            \"\"\"Bus width.\"\"\"
            return f"root-{n}"

        def top_task(width, dep=needs(lib.show)):
            record("top_task", width=width)
    """

    def test_an_included_zestfile_uses_its_own_type_hint(self, project):
        project.zestfile(self.ROOT)
        project.zestfile(
            """
            from zest_testing import record

            def show(width: int = 1):
                record("lib.show", width=width, width_type=type(width).__name__)
        """,
            dir="lib",
        )
        r = project.zest("top_task", "width=4")
        assert r.ok, r
        assert project.events("top_task")[0]["width"] == "root-4"
        [event] = project.events("lib.show")
        assert (event["width"], event["width_type"]) == (4, "int")

    def test_an_included_zestfile_uses_its_own_definition(self, project):
        project.zestfile(self.ROOT)
        project.zestfile(
            """
            from zest import parameter
            from zest_testing import record

            @parameter
            def width(n: int = 8) -> str:
                \"\"\"Bus width.\"\"\"
                return f"lib-{n}"

            def show(width):
                record("lib.show", width=width)
        """,
            dir="lib",
        )
        r = project.zest("top_task", "width=4")
        assert r.ok, r
        assert project.events("top_task")[0]["width"] == "root-4"
        assert project.events("lib.show")[0]["width"] == "lib-4"

    def test_the_default_applies_only_to_the_defining_zestfile(self, project):
        project.zestfile(self.ROOT)
        project.zestfile(
            """
            from zest_testing import record

            def show(width: int = 1):
                record("lib.show", width=width)
        """,
            dir="lib",
        )
        r = project.zest("top_task")
        assert r.ok, r
        assert project.events("top_task")[0]["width"] == "root-8"
        assert project.events("lib.show")[0]["width"] == 1


class TestConflictingDefinitions:
    """ "Zest warns when two Zestfiles in the same invocation define the same parameter with
    different types." """

    ROOT = """
        from zest import include, needs, parameter
        from zest_testing import record

        lib = include("lib")

        @parameter
        def width(n: int = 8) -> int:
            \"\"\"Bus width.\"\"\"
            return n

        def top_task(width, dep=needs(lib.show)):
            record("top_task", width=width)
    """

    LIB = """
        from zest import parameter
        from zest_testing import record

        @parameter
        def width(n: {type} = {default}) -> {type}:
            \"\"\"Bus width.\"\"\"
            return n

        def show(width):
            record("lib.show", width=width)
    """

    @staticmethod
    def _warning(output: str) -> bool:
        return any(re.search(r"warn", line, re.IGNORECASE) and "width" in line for line in output.splitlines())

    def test_different_types_warn(self, project):
        # ASSUMPTION: a "type" here is the type of the argument and of the returned value; both
        # differ in this test. The warning doesn't stop the invocation.
        project.zestfile(self.ROOT)
        project.zestfile(self.LIB.format(type="str", default='"8"'), dir="lib")
        r = project.zest("top_task", "width=4")
        assert r.ok, r
        assert self._warning(r.output), r
        assert project.events("top_task")[0]["width"] == 4
        assert project.events("lib.show")[0]["width"] == "4"

    def test_same_types_dont_warn(self, project):
        project.zestfile(self.ROOT)
        project.zestfile(self.LIB.format(type="int", default="8"), dir="lib")
        r = project.zest("top_task", "width=4")
        assert r.ok, r
        assert not self._warning(r.output), r
        assert project.count("top_task") == 1
