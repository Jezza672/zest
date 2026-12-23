"""The text of a pytest test that didn't pass (wiki Architecture §8, pytest plugin; Details, Tests and the pytest plugin)."""

from zest.core.encoding import encode
from zest.exec.protocol import ErrorInfo
from zest.session.ports import FailedRun, Rerun
from zest.surfaces import reports


def failure(task="leaf", own=(), message="leaf broke", traceback="", rerun=None):
    error = ErrorInfo("TaskFailed", message, traceback, not traceback)
    return FailedRun(task, own, error, (), (), rerun or Rerun("leaf", (), "", ()))


def test_a_failed_test_shows_the_failure_the_rerun_command_and_the_end_of_the_log():
    text = reports.failed_test_report(failure("check"), (), False, "line 1\nline 2\n", "")
    assert text.splitlines()[0] == "check failed: leaf broke"
    assert "  rerun with: zest leaf" in text
    assert text.endswith("end of the log of check:\n  line 1\n  line 2")


def test_only_the_last_lines_of_a_long_log_are_shown():
    log = "".join(f"line-{i}\n" for i in range(200))
    text = reports.failed_test_report(failure(), (), False, log, "")
    shown = [line.strip() for line in text.splitlines() if line.startswith("  line-")]
    assert len(shown) == reports.LOG_LINES_IN_TEST_REPORT
    assert shown[-1] == "line-199"


def test_a_test_whose_dependency_failed_names_the_dependency_and_the_chain():
    text = reports.failed_test_report(failure("leaf_task"), ("top_test",), False, "", "")
    assert text.splitlines()[0] == "dependency `leaf_task` failed"
    assert "top_test -> leaf_task failed: leaf broke" in text
    assert "\u2192" not in text


def test_a_longer_chain_lists_every_task_down_to_the_dependency():
    text = reports.failed_test_report(failure("c"), ("a", "b"), False, "", "")
    assert "a -> b -> c failed" in text


def test_a_repeated_failure_points_to_the_first_report_and_doesnt_show_the_message_again():
    text = reports.failed_test_report(failure("leaf_task"), ("second",), True, "log text", "")
    assert (
        text
        == "dependency `leaf_task` failed\nsecond -> leaf_task failed; the full report is with the first test that needs it"
    )
    assert "leaf broke" not in text


def test_the_values_of_the_failed_run_are_in_its_label():
    text = reports.failed_test_report(failure("sim", own=(("seed", encode(3)),)), ("t",), False, "", "")
    assert "t -> sim (seed=3) failed" in text


def test_a_traceback_replaces_the_message():
    text = reports.failed_test_report(
        failure(traceback="Traceback (most recent call last):\n  boom\n"), (), False, "", ""
    )
    assert text.startswith("Traceback (most recent call last):\n  boom\nleaf failed\n")


def test_a_message_without_a_failed_run_is_the_whole_report():
    assert reports.failed_test_report(None, (), False, "", "check failed: two writes") == "check failed: two writes"


def test_a_message_goes_before_the_failure_it_goes_with():
    text = reports.failed_test_report(failure("src"), ("t",), False, "", "a source that a sweep needs failed")
    assert text.splitlines()[:2] == ["dependency `src` failed", "a source that a sweep needs failed"]


def test_failure_text_has_the_traceback_or_the_message_the_notes_and_the_rerun_command():
    error = ErrorInfo("TaskFailed", "no good", "", True, ("scratch kept at /x",))
    assert reports.failure_text("t \u2192 leaf", error, "zest leaf") == (
        "t \u2192 leaf failed: no good\n  scratch kept at /x\n  rerun with: zest leaf\n"
    )
