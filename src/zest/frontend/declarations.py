"""Inert declaration objects: what Zestfiles create with decorators and calls.

They only record what they were given; nothing is analysed while a Zestfile loads.
"""

import types

from zest.core.ir import HIDDEN
from zest.frontend import ownership


class TaskFailed(Exception):
    """Raise to fail a task with a message and no traceback."""


class TaskDecl:
    """A task: a function defined in a Zestfile, with the flags its decorators gave it."""

    def __init__(self, fn, flags: int = 0):
        self.fn = fn
        self.name = fn.__name__
        self.flags = flags
        self.owner = ownership.current_owner()
        self.index = ownership.next_index(self.owner)
        self.__wrapped__ = fn
        self.__doc__ = fn.__doc__
        self.__module__ = fn.__module__
        self.__qualname__ = fn.__qualname__

    def __call__(self, *args, **kwargs):
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<task {self.name}>"


def _task_of(obj, what: str) -> TaskDecl:
    if isinstance(obj, TaskDecl):
        return obj
    if isinstance(obj, types.FunctionType):
        return TaskDecl(obj)
    raise TypeError(f"@{what} applies to a task function, not {type(obj).__name__}")


def _implicit(obj):
    """What the loader wraps around every public top-level function (J9): the function becomes a task."""
    if isinstance(obj, types.FunctionType):
        return TaskDecl(obj)
    return obj


def hidden(fn):
    """Mark a task as hidden: it can be run by name but isn't in the task list."""
    task = _task_of(fn, "hidden")
    task.flags |= HIDDEN
    return task


class _Marker:
    """The type of a parameter marker. Parameters annotated with one get their value from Zest."""

    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return self.name


# Annotations that name a parameter's role (§2). They are plain markers that a Zestfile can import and
# use in a signature; they carry only a name.
Out = _Marker("Out")
Scratch = _Marker("Scratch")
Unkeyed = _Marker("Unkeyed")
Interactive = _Marker("Interactive")
