"""`zest.mark`: records marks on tasks without importing pytest (wiki Architecture justifications, J46)."""

import subprocess
import sys

import pytest

import zest
from zest import mark
from zest.frontend.declarations import Mark, TaskDecl
from zest.session.pytest_session import marks_of


def plain():
    pass


def test_a_mark_is_recorded_on_the_task_it_decorates():
    task = mark.nightly(zest.test(plain))
    assert isinstance(task, TaskDecl)
    assert task.marks == [Mark("nightly")]


def test_a_mark_on_a_plain_function_makes_it_a_task():
    def check():
        pass

    task = mark.nightly(check)
    assert isinstance(task, TaskDecl) and task.fn is check
    assert task.marks == [Mark("nightly")]


def test_a_mark_with_arguments_is_recorded_with_them():
    def check():
        pass

    task = mark.timeout(600, unit="s")(check)
    assert task.marks == [Mark("timeout", (600,), (("unit", "s"),))]


def test_calling_a_mark_with_a_task_and_arguments_adds_arguments_instead_of_applying_it():
    decorator = mark.limit(1)
    again = decorator(2, mode="x")
    assert again.mark == Mark("limit", (1, 2), (("mode", "x"),))
    assert decorator.mark == Mark("limit", (1,))


def test_marks_are_listed_outermost_first():
    def check():
        pass

    task = mark.outer(mark.inner(zest.test(check)))
    assert [m.name for m in task.marks] == ["outer", "inner"]


def test_a_mark_doesnt_change_the_task_flags():
    from zest.core import ir

    task = mark.nightly(zest.test(plain))
    assert task.flags & ir.Flag.TEST


def test_a_name_that_starts_with_an_underscore_is_not_a_mark():
    with pytest.raises(AttributeError):
        mark._private  # noqa: B018


def test_bind_copies_the_marks_to_the_alias():
    def check(x: int = 1):
        pass

    task = mark.nightly(zest.test(check))
    alias = task.bind(x=2)
    assert alias.marks == [Mark("nightly")]
    alias.marks.append(Mark("other"))
    assert task.marks == [Mark("nightly")]


def test_the_repr_of_a_mark_decorator_shows_its_name():
    assert repr(mark.nightly) == "mark.nightly"


def test_marks_of_lists_zest_marks_then_pytest_marks_of_the_task_and_its_function():
    def check():
        pass

    check = pytest.mark.slow(check)
    task = pytest.mark.bench(mark.nightly(zest.test(check)))
    found = marks_of(task)
    assert found[0] == Mark("nightly")
    assert {m.name for m in found[1:]} == {"slow", "bench"}


def test_marks_of_keeps_the_arguments_of_a_pytest_mark():
    def check():
        pass

    task = pytest.mark.timeout(5, method="signal")(zest.test(check))
    assert marks_of(task) == (Mark("timeout", (5,), (("method", "signal"),)),)


def test_a_task_has_the_name_of_its_function_so_that_pytest_can_mark_it():
    task = zest.test(plain)
    assert task.__name__ == "plain"


def test_importing_zest_and_using_mark_doesnt_import_pytest():
    code = (
        "import sys\n"
        "from zest import mark, test\n"
        "@mark.nightly\n"
        "@test\n"
        "def t(): pass\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('pytest', '_pytest'))\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_bind_copies_the_pytest_marks_of_the_task_to_the_alias():
    def check(x: int = 1):
        pass

    task = pytest.mark.slow(zest.test(check))
    alias = task.bind(x=2)
    assert [m.name for m in marks_of(alias)] == ["slow"]
    getattr(alias, "pytestmark").append(pytest.mark.skip.mark)  # noqa: B009
    assert [m.name for m in marks_of(task)] == ["slow"]
