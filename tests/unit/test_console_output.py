"""What the console shows while runs execute: prefixes, held-back output and the status line."""

import io
import os

from zest.core.encoding import encode
from zest.state import logs
from zest.state.logs import LogRecord
from zest.surfaces.console import Console


class Tty(io.StringIO):
    """A stream that says it is a terminal."""

    def isatty(self):
        return True

    def fileno(self):
        raise OSError("not a real terminal")


def out(text, kind=logs.LogKind.STDOUT):
    return LogRecord(kind, 0.0, text.encode())


def make(tty=False):
    stream_out, stream_err = (Tty(), Tty()) if tty else (io.StringIO(), io.StringIO())
    return Console(stream_out, stream_err), stream_out, stream_err


def start(console, run_id, task, named, **values):
    console.run_started(run_id, task, [(k, encode(v)) for k, v in values.items()], named)


def test_the_output_of_a_named_task_is_shown_as_it_arrives():
    console, shown, _ = make()
    start(console, "r1", "build", True)
    console.record("r1", out("hello"))
    assert shown.getvalue() == "hello"


def test_the_output_of_a_task_that_wasnt_named_is_held_back_and_dropped_when_it_succeeds():
    console, shown, _ = make()
    start(console, "r1", "dep", False)
    console.record("r1", out("noise\n"))
    console.run_ended("r1", failed=False)
    assert shown.getvalue() == ""


def test_the_held_back_output_of_a_task_that_wasnt_named_is_shown_when_it_fails():
    console, shown, shown_err = make()
    start(console, "r1", "dep", False)
    console.record("r1", out("noise\n"))
    console.record("r1", out("trouble\n", logs.LogKind.STDERR))
    assert shown.getvalue() == "" and shown_err.getvalue() == ""
    console.run_ended("r1", failed=True)
    assert shown.getvalue() == "noise\n" and shown_err.getvalue() == "trouble\n"


def test_output_marked_quiet_isnt_shown_while_it_runs():
    console, shown, _ = make()
    start(console, "r1", "build", True)
    console.record("r1", out("secret\n", logs.LogKind.QUIET_STDOUT))
    assert shown.getvalue() == ""


def test_a_warning_from_a_task_that_wasnt_named_is_shown_at_once():
    console, _, shown_err = make()
    start(console, "r1", "dep", False)
    console.record("r1", out("careful", logs.LogKind.WARNING))
    assert shown_err.getvalue() == "warning: careful\n"


def test_each_line_starts_with_the_task_and_its_values_while_several_named_runs_execute():
    console, shown, _ = make()
    start(console, "r1", "work", True, i=0)
    start(console, "r2", "work", True, i=1)
    console.record("r1", out("a\nb\n"))
    console.record("r2", out("c\n"))
    assert shown.getvalue().splitlines() == ["work (i=0) | a", "work (i=0) | b", "work (i=1) | c"]


def test_a_line_that_arrives_in_pieces_is_shown_once_it_is_complete():
    console, shown, _ = make()
    start(console, "r1", "work", True, i=0)
    start(console, "r2", "work", True, i=1)
    console.record("r1", out("par"))
    assert shown.getvalue() == ""
    console.record("r1", out("tial\nnext"))
    assert shown.getvalue() == "work (i=0) | partial\n"
    console.run_ended("r1", failed=False)
    assert shown.getvalue().endswith("work (i=0) | next\n")


def test_lines_have_no_prefix_while_one_named_run_executes_next_to_a_dependency():
    console, shown, _ = make()
    start(console, "dep", "dep", False)
    start(console, "top", "top", True)
    console.record("top", out("x\n"))
    assert shown.getvalue() == "x\n"


def test_a_run_that_never_started_is_ignored_when_it_ends():
    console, shown, _ = make()
    console.run_ended("restored", failed=False)
    assert shown.getvalue() == ""


def test_no_status_line_is_drawn_unless_the_error_stream_is_a_terminal():
    console, shown, shown_err = make()
    start(console, "r1", "build", True)
    assert shown.getvalue() == "" and shown_err.getvalue() == ""


def test_the_status_line_lists_what_is_running_and_goes_when_it_ends():
    console, _, shown_err = make(tty=True)
    start(console, "r1", "slowprep", False)
    assert "running: slowprep" in shown_err.getvalue()
    console.run_ended("r1", failed=False)
    assert shown_err.getvalue().endswith("\r\x1b[2K")


def test_other_output_goes_over_the_status_line_and_the_line_comes_back():
    console, _, shown_err = make(tty=True)
    start(console, "r1", "slowprep", False)
    before = len(shown_err.getvalue())
    console.warning("careful")
    added = shown_err.getvalue()[before:]
    assert added.startswith("\r\x1b[2K") and "warning: careful\n" in added and added.endswith("running: slowprep")


def test_closing_the_console_takes_the_status_line_off():
    console, _, shown_err = make(tty=True)
    start(console, "r1", "slowprep", False)
    console.close()
    assert shown_err.getvalue().endswith("\r\x1b[2K")


def test_a_partial_line_is_shown_in_order_when_the_named_runs_drop_to_one():
    console, shown, _ = make()
    start(console, "r1", "work", True, i=0)
    start(console, "r2", "work", True, i=1)
    console.record("r1", out("par"))
    console.run_ended("r2", failed=False)
    console.record("r1", out("tial\nmore\n"))
    assert shown.getvalue() == "partial\nmore\n"


def test_labels_start_at_a_line_start_when_a_second_named_run_begins_mid_line():
    console, shown, _ = make()
    start(console, "r1", "work", True, i=0)
    console.record("r1", out("ab"))
    start(console, "r2", "work", True, i=1)
    console.record("r1", out("cd\nef\n"))
    assert shown.getvalue() == "abcd\nwork (i=0) | ef\n"


def test_a_line_that_stays_unfinished_after_a_second_named_run_begins_has_no_label():
    console, shown, _ = make()
    start(console, "r1", "work", True, i=0)
    console.record("r1", out("ab"))
    start(console, "r2", "work", True, i=1)
    console.record("r1", out("cd"))
    console.record("r1", out("\nef\n"))
    assert shown.getvalue() == "abcd\nwork (i=0) | ef\n"


def test_the_status_line_is_shortened_to_the_width_of_the_terminal(monkeypatch):
    monkeypatch.setattr(Tty, "fileno", lambda self: 2)
    monkeypatch.setattr(os, "get_terminal_size", lambda fd: os.terminal_size((20, 24)))
    console, _, shown_err = make(tty=True)
    start(console, "r1", "a_rather_long_task_name", False)
    assert shown_err.getvalue().endswith("\rrunning: a_rather_\u2026")
