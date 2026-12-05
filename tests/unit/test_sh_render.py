"""Rendering t-strings for `sh`: quoting, list expansion and the quote warning."""

import shlex
from pathlib import Path

from zest.exec.sh import render


def test_values_are_quoted_and_lists_expand():
    top = "so c"
    srcs = [Path("rtl/a b.sv"), Path("rtl/c.sv")]
    text, warnings = render(t"lint --top {top} {srcs}")
    assert text == "lint --top 'so c' 'rtl/a b.sv' rtl/c.sv"
    assert warnings == []


def test_an_empty_list_is_no_arguments_and_an_empty_string_is_one():
    assert render(t"a {[]} b")[0] == "a  b"
    assert render(t"a {''} b")[0] == "a '' b"


def test_numbers_and_paths_are_text():
    assert render(t"x {3} {Path('a')} {2.5}")[0] == "x 3 a 2.5"


def test_metacharacters_and_quotes_in_a_value_stay_in_the_value():
    assert render(t"echo {'a; rm -rf /'}")[0] == "echo 'a; rm -rf /'"
    assert render(t"echo {chr(39)}")[0] == "echo ''\"'\"''"


def test_quotes_around_a_value_warn():
    for text in (t"echo '{'x'}'", t'echo "{"x"}"'):
        assert len(render(text)[1]) == 1


def test_quotes_elsewhere_do_not_warn():
    assert render(t"echo 'a' {'x'} 'b'")[1] == []
    assert render(t"echo '{'x'} y'")[1] == []


def test_conversion_and_format_spec_apply_first():
    assert render(t"{'a b'!r}")[0] == shlex.quote("'a b'")
    assert render(t"{7:03d}")[0] == "007"
