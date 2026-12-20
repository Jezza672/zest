"""Token classification (wiki Architecture §1, *Lifecycle of an invocation*, step 1)."""

import pytest

from zest.core.errors import UsageError
from zest.surfaces import args


@pytest.mark.parametrize(
    "token, kind",
    [
        ("--list", "flag"),
        ("-C", "flag"),
        ("width=8", "value"),
        ("synth.width=8", "value"),
        ("value=a=b", "value"),
        ("cores/cpu:build", "path-task"),
        ("build", "task"),
        ("outer.inner.build", "task"),
    ],
)
def test_classify(token, kind):
    assert args.classify(token) == kind


def test_parse_everything_at_once():
    parsed = args.parse(["-C", "d", "a/b:build", "test", "width=8", "--all", "--on=farm", "--", "-x", "y"])
    assert parsed.flags == {"directory": "d", "all": True, "on": "farm"}
    assert parsed.tasks == [("a/b", "build"), (None, "test")]
    assert parsed.values == [("width", "8")]
    assert parsed.passthrough == ["-x", "y"]


def test_a_flag_that_takes_a_value_accepts_both_spellings():
    assert args.parse(["--on", "farm"]).flags == {"on": "farm"}
    assert args.parse(["--on=farm"]).flags == {"on": "farm"}


def test_rerun_takes_a_value_only_with_an_equals_sign():
    assert args.parse(["--rerun", "build"]).flags == {"rerun": True}
    assert args.parse(["--rerun=build,test"]).flags == {"rerun": "build,test"}


def test_unknown_flag_and_missing_value_are_usage_errors():
    with pytest.raises(UsageError):
        args.parse(["--nope"])
    with pytest.raises(UsageError):
        args.parse(["-C"])
    with pytest.raises(UsageError):
        args.parse(["--list=1"])
