"""The words of a failure: the chain, the rerun command, the list of tasks that didn't run, and how the console
turns a failed or restored run into text (wiki Architecture §1, *Inside the session*)."""

import io

from zest.core.encoding import encode
from zest.exec.protocol import ErrorInfo
from zest.session.ports import FailedRun, Rerun
from zest.surfaces import reports
from zest.surfaces.console import Console


class Utf8(io.StringIO):
    encoding = "utf-8"


def test_a_run_is_labelled_with_every_value_it_receives():
    own = [("x", encode(1)), ("mode", encode("fast"))]
    assert reports.run_label("synth", own) == "synth (x=1 mode=fast)"
    assert reports.run_label("synth", []) == "synth"


def test_a_chain_joins_the_task_names_and_the_failed_run_with_arrows():
    assert reports.chain_text(["final", "middle"], "broken (x=1)") == "final \u2192 middle \u2192 broken (x=1)"
    assert reports.chain_text([], "broken") == "broken"


def test_a_rerun_command_quotes_each_argument_and_repeats_the_directory_and_the_arguments_after_the_double_dash():
    command = reports.rerun_command("d:synth", ["top=a b", "x=1"], "sub dir", ["--flag", "it's"])
    assert command == "zest -C 'sub dir' d:synth 'top=a b' x=1 -- --flag 'it'\"'\"'s'"


def test_at_most_the_cap_of_tasks_that_didnt_run_are_listed_and_the_rest_are_counted():
    cap = reports.MAX_NOT_RUN_LISTED
    chains = [[f"t{i}"] for i in range(cap + 3)]
    lines = reports.not_run_lines(chains, "broken")
    assert lines == [f"t{i} \u2192 broken" for i in range(cap)] + ["3 more"]
    assert reports.not_run_lines(chains[:cap], "broken") == lines[:cap]
    assert reports.not_run_lines([], "broken") == []


def failed_run(others=()):
    return FailedRun(
        task="broken",
        own=(("x", encode(1)),),
        error=ErrorInfo("TaskFailed", "why", "", True),
        chain=("final", "middle"),
        others=tuple(others),
        rerun=Rerun("broken", ("x=1",), "", ()),
    )


def test_the_console_shows_a_failed_run_with_its_chain_and_the_command_that_runs_it_again():
    err = Utf8()
    Console(out=io.StringIO(), err=err).run_failed(failed_run())
    assert err.getvalue() == "final \u2192 middle \u2192 broken (x=1) failed: why\n  rerun with: zest broken x=1\n"


def test_the_console_lists_the_other_requested_tasks_that_couldnt_run():
    err = Utf8()
    Console(out=io.StringIO(), err=err).run_failed(failed_run([("left", "mid"), ("right",)]))
    assert err.getvalue().splitlines()[2:] == [
        "left \u2192 mid \u2192 broken (x=1) not run",
        "right \u2192 broken (x=1) not run",
    ]


def test_the_console_shows_a_restored_run_with_its_values():
    out = io.StringIO()
    Console(out=out, err=io.StringIO()).run_restored("synth", [("top", encode("soc"))], 0.0, 3.0)
    assert out.getvalue().startswith("synth (top=soc)  restored \u2014 ran ")
    assert out.getvalue().endswith(", saved 3s\n")
