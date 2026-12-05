"""Every error class maps to an exit code (J49)."""

import inspect

import pytest

from zest.core import errors as core_errors
from zest.state import errors as state_errors


def error_classes():
    for module in (core_errors, state_errors):
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ == module.__name__ and issubclass(cls, Exception):
                yield cls


@pytest.mark.parametrize("cls", list(error_classes()), ids=lambda c: c.__name__)
def test_has_an_exit_code(cls):
    if cls is core_errors.ZestError:
        return
    assert cls.exit_code in (1, 2)


def test_usage_errors_exit_2_and_failures_exit_1():
    assert core_errors.UsageError.exit_code == 2
    assert core_errors.RunFailed.exit_code == 1
