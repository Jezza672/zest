"""Inert declaration objects: what Zestfiles create with decorators and calls.

They only record what they were given; nothing is analysed while a Zestfile loads.
"""

import types

from zest.core.ir import HIDDEN
from zest.frontend import ownership


class TaskFailed(Exception):
    """Raise to fail a task with a message and no traceback."""


class TaskDecl:
    """A task: a function defined in a Zestfile, with the flags its decorators gave it.

    `fixed` holds the values `bind` gave to an alias, and `base` is the task an alias was made from.
    `links` holds what the decorator form of `needs` recorded.
    """

    def __init__(
        self,
        fn,
        flags: int = 0,
        fixed: dict | None = None,
        base: TaskDecl | None = None,
    ):
        self.fn = fn
        self.name = fn.__name__
        self.flags = flags
        self.fixed: dict = fixed or {}
        self.base = base
        self.links: list[Needs] = []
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

    def bind(self, **values) -> TaskDecl:
        """A new task that is this one with some parameter values fixed. Its runs are runs of this task."""
        alias = TaskDecl(
            self.fn, self.flags, {**self.fixed, **values}, self.base or self
        )
        alias.links = list(self.links)
        return alias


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

    def __getitem__(self, inner) -> Marked:
        return Marked(self, inner)


class Marked:
    """A marker applied to a type, such as `Unkeyed[int]`."""

    __slots__ = ("inner", "marker")

    def __init__(self, marker: _Marker, inner):
        self.marker = marker
        self.inner = inner

    def __repr__(self) -> str:
        return f"{self.marker!r}[{self.inner!r}]"


# Annotations that name a parameter's role (§2). They are plain markers that a Zestfile can import and
# use in a signature; they carry only a name.
Out = _Marker("Out")
Scratch = _Marker("Scratch")
Unkeyed = _Marker("Unkeyed")
Interactive = _Marker("Interactive")


class Needs:
    """A dependency on a task, with the parameter values the link fixes. As a parameter's default it names the
    task whose result the parameter receives; as a decorator it only orders the two."""

    __slots__ = ("fixed", "owner", "target")

    def __init__(self, target, **fixed):
        self.target = target
        self.fixed = fixed
        self.owner = ownership.current_owner()

    def __call__(self, fn):
        task = _task_of(fn, "needs")
        task.links.append(self)
        return task

    def __repr__(self) -> str:
        return f"needs({self.target!r})"


def needs(target, **fixed) -> Needs:
    """Declare a dependency on `target`, with some of its parameters fixed for this link."""
    return Needs(target, **fixed)


class ParameterDecl:
    """A shared parameter: a function that turns a command-line value into the value tasks receive."""

    def __init__(self, fn, choices=None):
        self.fn = fn
        self.name = fn.__name__
        self.choices = choices
        self.definition = None  # read lazily by `frontend.values`
        self.owner = ownership.current_owner()
        self.index = ownership.next_index(self.owner)
        self.__doc__ = fn.__doc__

    def __call__(self, *args, **kwargs):
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<parameter {self.name}>"


def parameter(fn=None, *, choices=None):
    """Define a shared parameter. `choices` is a function that lists the values the parameter accepts."""
    if fn is not None:
        return ParameterDecl(fn, choices)
    return lambda f: ParameterDecl(f, choices)
