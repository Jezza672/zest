"""Inert declaration objects: what Zestfiles create with decorators and calls.

They only record what they were given; nothing is analysed while a Zestfile loads.
"""

import os
import types
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from zest.core import ir
from zest.frontend import globbing, ownership

_NO_FLAGS = ir.Flag(0)


class TaskFailed(Exception):
    """Raise to fail a task with a message and no traceback."""


class TaskDecl:
    """A task: a function defined in a Zestfile, with the flags its decorators gave it.

    `fixed` holds the values `bind` gave to an alias, and `base` is the task an alias was made from.
    `module` is the module whose top-level code created it, which is where a worker finds it again when it
    has no owner. `links` holds what the decorator form of `needs` recorded, outermost first. `kind` says whether it is a
    task or a source, `local` holds the paths a `@cached(local=...)` keeps out of the shared cache, `version`
    is the `@cached(version=...)` number and `fingerprint` the function `@cached(fingerprint=...)` names.
    `modifies` holds the patterns of `@modifies`.
    """

    def __init__(
        self,
        fn: types.FunctionType,
        flags: ir.Flag = _NO_FLAGS,
        fixed: dict | None = None,
        base: TaskDecl | None = None,
        kind: ir.Kind = ir.Kind.TASK,
    ) -> None:
        self.fn = fn
        self.kind = kind
        self.local: tuple = ()
        self.version: object = None
        self.fingerprint: types.FunctionType | None = None
        self.creates: tuple[str, ...] = ()
        self.modifies: tuple[str, ...] = ()
        self.name = fn.__name__
        self.flags = flags
        self.fixed: dict = fixed or {}
        self.base = base
        self.links: list[Needs] = []
        self.owner = ownership.current_owner()
        self.module = ownership.current_module()
        # arguments, `allow_empty`, `exclude`
        self.static: tuple[tuple[str | os.PathLike[str], ...], bool, tuple[str | os.PathLike[str], ...]] | None = None
        self.__wrapped__ = fn
        self.__doc__ = fn.__doc__
        self.__module__ = fn.__module__
        self.__qualname__ = fn.__qualname__

    def __call__(self, *args: object, **kwargs: object) -> Any:  # noqa: ANN401 -- what the task returns
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<task {self.name}>"

    def bind(self, **values: object) -> TaskDecl:
        """A new task that is this one with some parameter values fixed. Its runs are runs of this task."""
        alias = TaskDecl(
            self.fn,
            self.flags,
            {**self.fixed, **values},
            self.base or self,
            self.kind,
        )
        alias.local = self.local
        alias.version = self.version
        alias.fingerprint = self.fingerprint
        alias.creates = self.creates
        alias.modifies = self.modifies
        alias.links = list(self.links)
        alias.static = self.static
        return alias


def _task_of(obj: object, what: str) -> TaskDecl:
    if isinstance(obj, TaskDecl):
        return obj
    if isinstance(obj, types.FunctionType):
        return TaskDecl(obj)
    raise TypeError(f"@{what} applies to a task function, not {type(obj).__name__}")


def _implicit(obj: object) -> object:
    """What the loader wraps around every public top-level function (J9): the function becomes a task."""
    if isinstance(obj, types.FunctionType):
        return TaskDecl(obj)
    return obj


def hidden(fn: object) -> TaskDecl:
    """Mark a task as hidden: it can be run by name but isn't in the task list."""
    task = _task_of(fn, "hidden")
    task.flags |= ir.Flag.HIDDEN
    return task


class _Marker:
    """The type of a parameter marker. Parameters annotated with one get their value from Zest."""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name

    def __getitem__(self, inner: object) -> Marked:
        return Marked(self, inner)


class Marked:
    """A marker applied to a type, such as `Unkeyed[int]`."""

    __slots__ = ("inner", "marker")

    def __init__(self, marker: _Marker, inner: object) -> None:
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

    def __init__(self, target: object, **fixed: object) -> None:
        self.target = target
        self.fixed = fixed
        self.owner = ownership.current_owner()

    def __call__(self, fn: object) -> TaskDecl:
        task = _task_of(fn, "needs")
        task.links.insert(0, self)
        return task

    def __repr__(self) -> str:
        return f"needs({self.target!r})"


def needs(target: object, **fixed: object) -> Needs:
    """Declare a dependency on `target`: a task, a source or `choose(...)`. Keyword arguments fix some of its
    parameters for this link, or sweep them with `each(...)`."""
    return Needs(target, **fixed)


class EachDecl:
    """The values a parameter sweeps: an iterable, a function of parameters, or a task or source whose
    result is iterable."""

    __slots__ = ("_values", "arg")

    def __init__(self, arg: Any) -> None:  # noqa: ANN401 -- an iterable, function or task from a Zestfile
        self.arg = arg
        self._values: list | None = None

    def values(self) -> list:
        """The values of an iterable, taken once so that a generator isn't consumed twice."""
        if self._values is None:
            self._values = list(self.arg)
        return self._values


def each(arg: Any) -> EachDecl:  # noqa: ANN401 -- an iterable, function or task from a Zestfile
    """Sweep a parameter over `arg`."""
    return EachDecl(arg)


class ChooseDecl:
    """A dependency picked by the value of a parameter: `choose("target", fpga=fpga_flow, asic=asic_flow)`."""

    __slots__ = ("branches", "default", "param")

    def __init__(self, param: str, default: str | None = None, **branches: object) -> None:
        self.param = param
        self.default = default
        self.branches = branches


def choose(param: str, default: str | None = None, **branches: object) -> ChooseDecl:
    """Choose a dependency from the value of the parameter `param`; `default` is that parameter's default."""
    return ChooseDecl(param, default, **branches)


def static_paths(
    patterns: Sequence[str | os.PathLike[str]],
    allow_empty: bool = False,
    exclude: Sequence[str | os.PathLike[str]] = (),
    owner: str | None = None,
) -> list[Path]:
    """The files that the arguments of a static source name, as absolute paths (see `frontend.globbing`).

    Relative patterns start at the working directory, which is the directory of the Zestfile that owns the
    source, or the project root for a source no Zestfile owns. `owner` is the module name of that Zestfile:
    `**` doesn't go into the output locations its declarations give (`frontend.loader.output_locations`).

    Raises:
        TaskFailed: a name that isn't a file, or a glob that matches nothing and isn't allowed to.
    """
    # Deferred because zest.frontend.loader imports this module.
    from zest.frontend import loader

    skip = loader.owner_locations(owner)
    try:
        return globbing.expand(patterns, os.getcwd(), allow_empty, exclude, skip)
    except globbing.EvaluationError as e:
        raise TaskFailed(str(e)) from None


def _static_source(
    patterns: tuple[str | os.PathLike[str], ...],
    allow_empty: bool,
    exclude: tuple[str | os.PathLike[str], ...],
    owner: str | None,
) -> types.FunctionType:
    def static_source() -> list[Path]:
        return static_paths(patterns, allow_empty, exclude, owner)

    shown = ", ".join(repr(os.fspath(p)) for p in patterns)
    static_source.__name__ = static_source.__qualname__ = f"source({shown})"
    return static_source


def _exclusions(exclude: object) -> tuple[str | os.PathLike[str], ...]:
    """The `exclude` argument of a static source as a tuple, or a `TypeError` when it isn't a list or tuple of
    names and globs. A set or a dict is refused because it has no order."""
    if exclude is None:
        return ()
    found = tuple(exclude) if isinstance(exclude, (list, tuple)) else None
    if found is None or not all(isinstance(e, (str, os.PathLike)) for e in found):
        raise TypeError('`exclude` takes a list of file names and globs: pass a list, such as `exclude=["vendor/**"]`')
    return found


def source(
    *args: Any,  # noqa: ANN401 -- a function, file name or glob from a Zestfile, which `source` checks
    allow_empty: bool = False,
    exclude: Sequence[str | os.PathLike[str]] | None = None,
) -> TaskDecl:
    """Declare a source: evaluated on every invocation and hidden.

    `@source` on a function makes a dynamic source. `source("a.toml", "dir/*.yaml")` makes a static source,
    whose result is the list of absolute `Path`s that its file names and globs match. A glob that matches
    nothing is an error, unless `allow_empty=True`. `exclude` lists names and globs, with the same rules as
    the arguments, whose files the source leaves out; `exclude=["vendor/**"]` leaves out everything below
    `vendor`.

    Raises:
        TypeError: `allow_empty` or `exclude` on a dynamic source, or an argument that isn't a function, a name
            or a glob, or an `exclude` that isn't a list of names and globs.
    """
    if len(args) == 1 and isinstance(args[0], (TaskDecl, types.FunctionType)):
        if allow_empty:
            raise TypeError("`allow_empty` belongs to a static source, which lists files")
        if exclude is not None:
            raise TypeError("`exclude` belongs to a static source, which lists files")
        task = _task_of(args[0], "source")
    elif args and all(isinstance(a, (str, os.PathLike)) for a in args):
        omitted = _exclusions(exclude)
        task = TaskDecl(_static_source(args, allow_empty, omitted, ownership.current_owner()))
        task.static = (args, allow_empty, omitted)
    else:
        raise TypeError("`source` takes a function, or the file names and globs of a static source")
    task.kind = ir.Kind.SOURCE
    task.flags |= ir.Flag.ALWAYS | ir.Flag.HIDDEN
    return task


def creates(*paths: str) -> Callable[[object], TaskDecl]:
    """Declare the paths a task writes at fixed places, relative to its Zestfile, as `@creates("gen/{block}.h")`.
    A path can use the task's parameters. Several paths, and several uses of the decorator, add up."""
    for path in paths:
        if not isinstance(path, str):
            raise TypeError(f"@creates takes paths as strings, not {type(path).__name__}")

    def apply(fn: object) -> TaskDecl:
        task = _task_of(fn, "creates")
        task.creates = (*task.creates, *paths)
        return task

    return apply


def modifies(*patterns: str) -> Callable[[object], TaskDecl]:
    """Declare the files a task edits in place, as `@modifies("rtl/**/*.sv")`, relative to its Zestfile."""
    for pattern in patterns:
        if not isinstance(pattern, str):
            raise TypeError(f"@modifies takes patterns as strings, not {type(pattern).__name__}")

    def apply(fn: object) -> TaskDecl:
        task = _task_of(fn, "modifies")
        task.modifies = (*task.modifies, *patterns)
        return task

    return apply


def always(fn: object) -> TaskDecl:
    """Mark a task as never cached, even if it produces files."""
    task = _task_of(fn, "always")
    task.flags |= ir.Flag.ALWAYS
    return task


def test(fn: object) -> TaskDecl:
    """Mark a task as a test. A test is cached: it is skipped while its inputs haven't changed."""
    task = _task_of(fn, "test")
    task.flags |= ir.Flag.TEST | ir.Flag.CACHED
    return task


def cached(
    fn: object = None,
    *,
    local: Sequence[str] = (),
    version: object = None,
    fingerprint: types.FunctionType | None = None,
) -> TaskDecl | Callable[[object], TaskDecl]:
    """Mark a task as cached, as `@cached`, `@cached(local=...)`, `@cached(version=2)` or
    `@cached(fingerprint=fn)`. A different `version` makes the task rerun; `fingerprint` is a function from an
    output file to the bytes that stand for it when results are compared."""

    def apply(f: object) -> TaskDecl:
        task = _task_of(f, "cached")
        task.flags |= ir.Flag.CACHED
        task.local = tuple(local)
        task.version = version
        task.fingerprint = fingerprint
        return task

    return apply if fn is None else apply(fn)


class ParameterDecl:
    """A shared parameter: a function that turns a command-line value into the value tasks receive."""

    def __init__(self, fn: types.FunctionType, choices: Callable[[], Iterable[object]] | None = None) -> None:
        self.fn = fn
        self.name = fn.__name__
        self.choices = choices
        self.definition = None  # read lazily by `frontend.values`
        self.owner = ownership.current_owner()
        self.__doc__ = fn.__doc__

    def __call__(self, *args: object, **kwargs: object) -> object:
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<parameter {self.name}>"


def parameter(
    fn: types.FunctionType | None = None, *, choices: Callable[[], Iterable[object]] | None = None
) -> ParameterDecl | Callable[[types.FunctionType], ParameterDecl]:
    """Define a shared parameter. `choices` is a function that lists the values the parameter accepts."""
    if fn is not None:
        return ParameterDecl(fn, choices)
    return lambda f: ParameterDecl(f, choices)
