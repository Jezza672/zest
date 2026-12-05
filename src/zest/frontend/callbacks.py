"""Calling code from a Zestfile on the invoker's behalf: choice functions and `@parameter` functions.

Each call runs with the Zestfile's own directory as the working directory (architecture.md §2). Errors
the Zestfile's code raises become `UsageError`s that carry the message.
"""

import contextlib
import os
from collections.abc import Generator
from typing import Any

from zest.core.errors import UsageError

SHOWN = 3  # how many choices a listing shows when there are more than SHOWN + 1


@contextlib.contextmanager
def in_directory(directory: str) -> Generator[None]:
    """Run the block with `directory` as the working directory, then go back."""
    saved = os.getcwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(saved)


def call_choices(fn: Any, directory: str, name: str) -> list[str]:
    """The choices a `@parameter(choices=fn)` function lists, as text, in the order it gives them.

    Raises `UsageError` when the function fails or doesn't return an iterable.
    """
    try:
        with in_directory(directory):
            listed = [str(choice) for choice in fn()]
    except Exception as e:
        raise UsageError(f"the choices function of `{name}` failed: {e}") from e
    return listed


def call_parameter(fn: Any, argument: object, directory: str, name: str) -> Any:
    """The value a `@parameter` function gives for `argument`.

    Raises `UsageError` with the function's message when it raises.
    """
    try:
        with in_directory(directory):
            return fn(argument)
    except Exception as e:
        raise UsageError(f"`{name}`: {e}") from e


def show_choices(choices: list[str]) -> str:
    """Choices as `a|b|c`. A long list shows its first few and a count: `a|b|c|… (42)`."""
    if len(choices) <= SHOWN + 1:
        return "|".join(choices)
    return "|".join(choices[:SHOWN]) + f"|… ({len(choices)})"
