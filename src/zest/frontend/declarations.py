"""Declaration objects that Zestfiles create with decorators and calls: tasks, sources, dependencies, parameters.

Each object records what it was given and nothing else. Nothing is analysed while a Zestfile loads, so
importing a Zestfile stays cheap. The loader and the planner read the records later (wiki Architecture §2).
"""

import os
import sys
import types
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, NamedTuple

from zest.core import ir
from zest.core.errors import UsageError
from zest.core.locations import DEFAULT_OUTPUT_DIR
from zest.core.resources import ALL_EXECUTORS, LOCAL_EXECUTOR, template_fields
from zest.frontend import globbing, ownership

_NO_FLAGS = ir.Flag(0)

POOLS = "__zest_pools__"
"""The attribute of a Zestfile's module that holds the pools it declares."""

SETTINGS = "__zest_settings__"
"""The attribute of a Zestfile's module that holds what it gave to `settings(...)`."""

PRESETS = "__zest_presets__"
"""The attribute of a Zestfile's module that holds the presets it declares."""

EXECUTORS = "__zest_executors__"
"""The attribute of a Zestfile's module that holds the executors it declares."""


class TaskFailed(Exception):
    """Fails the task that raises it, with a message and no traceback.

    Any other exception also fails a task, but Zest prints its traceback. Raise `TaskFailed` for a failure the
    user caused or can fix, such as a missed target.

    Args:
        message: The text Zest prints as the reason the task failed.

    Examples:
        ```python
        def check_timing(netlist=needs(synth)):
            if _worst_slack(netlist.parent / "timing.rpt") < 0:
                raise TaskFailed("timing target not met")
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#tasks.
    """


class TaskDecl:
    """A task: a function defined in a Zestfile, with the flags its decorators gave it.

    Every public function in a Zestfile becomes one without a decorator, and each decorator in this module
    returns one. Calling it calls the function.

    Attributes:
        fn: The function the Zestfile defined.
        kind: Whether this is a task or a source.
        local: The patterns of `@cached(local=...)`, whose files stay out of the shared cache.
        version: The value of `@cached(version=...)`, or None.
        fingerprint: The function `@cached(fingerprint=...)` names, or None.
        creates: The path templates of `@creates`.
        modifies: The patterns of `@modifies`.
        uses: The (resource, amount) pairs of `@uses`, where an amount is a number or a function of the task's
            parameters.
        runs_on: The executors of `@runs_on`, in order of preference; empty for a task that runs locally.
        name: The function's name.
        flags: The flags the decorators set.
        fixed: The parameter values that `bind` gave to an alias.
        base: The task an alias was made from, or None.
        links: What the decorator form of `needs` recorded, outermost first.
        owner: The module name of the Zestfile that created it, or None (wiki Architecture §2).
        module: The module whose top-level code created it. A worker finds the task there again when it has no
            owner.
        static: For a static source, its patterns, `allow_empty` and `exclude`; None otherwise.
        marks: The marks `mark` recorded on it, outermost first; the pytest plugin turns them into pytest marks.

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#tasks.
    """

    def __init__(
        self,
        fn: types.FunctionType,
        flags: ir.Flag = _NO_FLAGS,
        fixed: dict | None = None,
        base: TaskDecl | None = None,
        kind: ir.Kind = ir.Kind.TASK,
    ) -> None:
        """Wrap a function as a task.

        Args:
            fn: The function the Zestfile defined.
            flags: The flags the task starts with.
            fixed: Parameter values fixed by `bind`; None for none.
            base: The task an alias was made from; None for a task that isn't an alias.
            kind: Whether the object is a task or a source.
        """
        self.fn = fn
        self.kind = kind
        self.local: tuple = ()
        self.version: object = None
        self.fingerprint: types.FunctionType | None = None
        self.creates: tuple[str, ...] = ()
        self.modifies: tuple[str, ...] = ()
        self.uses: tuple[tuple[str, int | types.FunctionType], ...] = ()
        self.runs_on: tuple[str, ...] = ()
        self.name = fn.__name__
        self.flags = flags
        self.fixed: dict = fixed or {}
        self.base = base
        self.links: list[Needs] = []
        self.marks: list[Mark] = []
        self.owner = ownership.current_owner()
        self.module = ownership.current_module()
        # arguments, `allow_empty`, `exclude`
        self.static: tuple[tuple[str | os.PathLike[str], ...], bool, tuple[str | os.PathLike[str], ...]] | None = None
        self.__wrapped__ = fn
        self.__name__ = fn.__name__  # pytest only marks objects that have a name
        self.__doc__ = fn.__doc__
        self.__module__ = fn.__module__
        self.__qualname__ = fn.__qualname__

    def __call__(self, *args: object, **kwargs: object) -> Any:  # noqa: ANN401 -- what the task returns
        """Call the function directly, outside the graph, with the given arguments.

        Args:
            *args: Positional arguments for the function.
            **kwargs: Keyword arguments for the function.

        Returns:
            What the function returns.
        """
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        """The task's name in angle brackets."""
        return f"<task {self.name}>"

    def bind(self, **values: object) -> TaskDecl:
        """Make an alias: a task that is this one with some parameter values fixed.

        The alias is listed like any other task, and its runs are runs of this task.

        Args:
            **values: The parameters to fix, by name. They add to values fixed by an earlier `bind`.

        Returns:
            The alias. This task isn't changed.

        Examples:
            ```python
            small_synth = synth.bind(width=8)
            ```

        See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#aliases.
        """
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
        alias.uses = self.uses
        alias.runs_on = self.runs_on
        alias.links = list(self.links)
        alias.marks = list(self.marks)
        if hasattr(self, "pytestmark"):  # set on a task by `@pytest.mark`
            setattr(alias, "pytestmark", list(getattr(self, "pytestmark")))  # noqa: B009, B010
        alias.static = self.static
        return alias


def _task_of(obj: object, what: str) -> TaskDecl:
    """Turn what a decorator was applied to into a task.

    Args:
        obj: A task, or a plain function that becomes one.
        what: The decorator's name, for the error message.

    Returns:
        `obj` when it is already a task, otherwise a new task for the function.

    Raises:
        TypeError: `obj` is neither a task nor a function.
    """
    if isinstance(obj, TaskDecl):
        return obj
    if isinstance(obj, types.FunctionType):
        return TaskDecl(obj)
    raise TypeError(f"@{what} applies to a task function, not {type(obj).__name__}")


def _implicit(obj: object) -> object:
    """Make a task of a public top-level function.

    The loader wraps every public top-level object of a Zestfile in this call (J9).

    Args:
        obj: A value a Zestfile bound at its top level.

    Returns:
        A task when `obj` is a function; any other value, unchanged.
    """
    if isinstance(obj, types.FunctionType):
        return TaskDecl(obj)
    return obj


def hidden(fn: object) -> TaskDecl:
    """Hide a task: it can be run by name but isn't in the task list.

    `zest --list --all` shows hidden tasks too. Sources are always hidden.

    Args:
        fn: The task function to hide.

    Returns:
        The task, so decorators stack.

    Raises:
        TypeError: `fn` isn't a task function.

    Examples:
        ```python
        @hidden
        def regenerate_golden():
            ...
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#hiding-tasks.
    """
    task = _task_of(fn, "hidden")
    task.flags |= ir.Flag.HIDDEN
    return task


class _Marker:
    """The type of a parameter marker such as `Out`. A parameter annotated with one gets its value from Zest.

    Attributes:
        name: The marker's name as a Zestfile writes it.
    """

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        """Make a marker.

        Args:
            name: The marker's name as a Zestfile writes it.
        """
        self.name = name

    def __repr__(self) -> str:
        """The marker's name."""
        return self.name

    def __getitem__(self, inner: object) -> Marked:
        """Apply the marker to a type, as `Unkeyed[int]`.

        Args:
            inner: The type the marker applies to.

        Returns:
            The type with the marker.
        """
        return Marked(self, inner)


class Marked:
    """A marker applied to a type, such as `Unkeyed[int]`.

    Attributes:
        marker: The marker.
        inner: The type the marker was applied to.
    """

    __slots__ = ("inner", "marker")

    def __init__(self, marker: _Marker, inner: object) -> None:
        """Pair a marker with a type.

        Args:
            marker: The marker.
            inner: The type the marker applies to.
        """
        self.marker = marker
        self.inner = inner

    def __repr__(self) -> str:
        """The marker applied to the type, as it is written in a Zestfile."""
        return f"{self.marker!r}[{self.inner!r}]"


# Annotations that name a parameter's role (wiki Architecture §2). A Zestfile imports them and uses them in a
# signature; each carries only a name.
Out = _Marker("Out")
"""Annotation for a parameter that receives the task's output directory.

Zest gives the task `zest-out/<task>/<hash>/` next to the Zestfile, empties it before the task runs, and caches
and restores everything written in it as a unit. A template as the default chooses another directory, relative
to the Zestfile and able to use the task's parameters: `out: Out = ".build/sim/seed_{seed}/{hash}/"`, where
`{hash}` stands for the parameter values the template doesn't name. A task that takes `Out` is cached.

Two runs in one invocation that would use the same directory are an error. A parameter with `Out` can't be given
on the command line.

Examples:
    ```python
    def generate(*, out: Out) -> Path:
        path = out / "name.txt"
        path.write_text("John")
        return path
    ```

See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#output-directories.
"""
Scratch = _Marker("Scratch")
"""Annotation for a parameter that receives a fresh, empty temporary directory.

For tools that leave scratch files in their working directory. A `Scratch` directory isn't cached. It is
in the temp directory of the machine that runs the task, and is deleted when the task succeeds and kept when it
fails. The `scratch-dir` setting moves it. A `Scratch` parameter can't be given a value on the command line.

Examples:
    ```python
    def run(*, tmp: Scratch):
        sh("some-tool", cwd=tmp)
    ```

See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#output-directories.
"""
Unkeyed = _Marker("Unkeyed")
"""Annotation for a parameter whose value doesn't affect the task's results.

Changing an `Unkeyed` value doesn't rerun a cached task and doesn't change the output directory. Zest can't
check that the outputs really don't depend on the value; that is a promise the Zestfile makes.

Two runs in one invocation that differ only in `Unkeyed` values share an output directory, which is an error.

Examples:
    ```python
    def synth(top: str, jobs: Unkeyed[int] = 8, *, out: Out):
        ...
    ```

See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#parameters-that-dont-affect-results.
"""
Interactive = _Marker("Interactive")
"""Annotation for a bool parameter that turns on an interactive run of the task.

When the parameter is true (`gui=true` in the example), the run has the terminal to itself, isn't cached or
restored, and tasks downstream of it run without storing results. Without it the task is cached as usual. Use
`Interactive` instead of `bool`, because a plain `bool` would restore the first session's result instead of
opening the UI again.

Examples:
    ```python
    def synth(top: str, gui: Interactive = False, srcs=needs(design_files), *, out: Out) -> Path:
        mode = "--gui" if gui else "--batch"
        sh(t"synth-tool {mode} --top {top} {srcs}", cwd=out)
        return out / "netlist.v"
    ```

See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#interactive-tasks.
"""


class Needs:
    """A dependency on a task, with the parameter values the link fixes.

    As a parameter's default it names the task whose result the parameter receives. As a decorator it only
    orders the two tasks.

    Attributes:
        target: The task, source or `choose(...)` that the link depends on.
        fixed: The parameter values this link fixes or sweeps, by name.
        owner: The module name of the Zestfile that wrote the link, or None.
    """

    __slots__ = ("fixed", "owner", "target")

    def __init__(self, target: object, **fixed: object) -> None:
        """Record a dependency.

        Args:
            target: The task, source or `choose(...)` to depend on.
            **fixed: Parameters of the target that this link fixes, or sweeps with `each(...)`.
        """
        self.target = target
        self.fixed = fixed
        self.owner = ownership.current_owner()

    def __call__(self, fn: object) -> TaskDecl:
        """Use the dependency as a decorator.

        Args:
            fn: The task function that depends on the target.

        Returns:
            The task, with the link added in front of the links already recorded.

        Raises:
            TypeError: `fn` isn't a task function.
        """
        task = _task_of(fn, "needs")
        task.links.insert(0, self)
        return task

    def __repr__(self) -> str:
        """The dependency as a call of `needs`."""
        return f"needs({self.target!r})"


def needs(target: object, **fixed: object) -> Needs:
    """Declare a dependency on another task, a source or a `choose(...)`.

    As the default of a parameter, the parameter receives the dependency's return value. As a decorator, the
    dependency runs first and its value isn't used. Parameters of the target that aren't fixed here are passed
    through from the invocation.

    Args:
        target: The task, source or `choose(...)` to depend on.
        **fixed: Parameters of the target to fix for this link, or to sweep with `each(...)`.

    Returns:
        The dependency.

    Raises:
        UsageError: `target` isn't a task, a source or `choose(...)`, or `fixed` names a parameter that the target
            doesn't have. Zest reports this when it loads the Zestfile.

    Examples:
        ```python
        def greet(name_file=needs(generate)):
            print(f"hello, {name_file.read_text()}!")

        def compare(small=needs(synth, width=8), large=needs(synth, width=64)):
            ...

        @needs(generate_headers)
        def build():
            ...
        ```

        A decorator on something that isn't a task function fails with `TypeError: @needs applies to a task
        function, not <type>`.

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#dependencies.
    """
    return Needs(target, **fixed)


class EachDecl:
    """The values a parameter sweeps.

    They are an iterable, a function of parameters, or a task or source with an iterable result.

    Attributes:
        arg: What the Zestfile passed to `each`.
    """

    __slots__ = ("_values", "arg")

    def __init__(self, arg: Any) -> None:  # noqa: ANN401 -- an iterable, function or task from a Zestfile
        """Record what to sweep over.

        Args:
            arg: An iterable, a function of parameters, or a task or source whose result is iterable.
        """
        self.arg = arg
        self._values: list | None = None

    def values(self) -> list:
        """Read the values of an iterable `arg` once, so that a generator isn't consumed twice."""
        if self._values is None:
            self._values = list(self.arg)
        return self._values


def each(arg: Any) -> EachDecl:  # noqa: ANN401 -- an iterable, function or task from a Zestfile
    """Run a dependency once for each value, or sweep a task's own parameter over the values.

    Each point is a separate run, cached on its own and run in parallel with the others. A parameter that
    depends on `needs(..., seed=each(...))` receives a mapping from the swept values to the results; its keys
    are named tuples of the swept parameters. Several `each` values give every combination.

    Args:
        arg: A list or other iterable, a source or task whose result is iterable, or a function of parameters
            such as `lambda n: range(n)`, where `n` becomes a parameter of the task.

    Returns:
        The sweep, for use as a parameter's default or as a keyword argument of `needs`.

    Examples:
        ```python
        def regress(runs=needs(sim, seed=each(range(100)))):
            failed = [key.seed for key, result in runs.items() if not result.passed]
            ...

        def sim(seed: int = each(range(100)), *, out: Out) -> SimResult:
            ...
        ```

        A source's result can be swept only when it is a list, a tuple or a range; a `str`, `bytes` or set is an
        error.

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#fanning-out.
    """
    return EachDecl(arg)


class ChooseDecl:
    """A dependency picked by the value of a parameter: `choose("target", fpga=fpga_flow, asic=asic_flow)`.

    Attributes:
        param: The parameter whose value picks the branch.
        default: The parameter's default, or None when it is required.
        branches: The dependency of each value, by value.
    """

    __slots__ = ("branches", "default", "param")

    def __init__(self, param: str, default: str | None = None, **branches: object) -> None:
        """Record the branches.

        Args:
            param: The parameter whose value picks the branch.
            default: The value the parameter has when none is given; None makes the parameter required.
            **branches: The dependency to use for each value of `param`.
        """
        self.param = param
        self.default = default
        self.branches = branches


def choose(param: str, default: str | None = None, **branches: object) -> ChooseDecl:
    """Choose which dependency to use from the value of a parameter.

    `param` becomes a parameter of the task with one choice for each branch, and `--help` shows every branch.

    Args:
        param: The name of the parameter whose value picks the branch.
        default: The value `param` has when the command line gives none. Without it the parameter is required.
        **branches: The dependency for each value of `param`, such as `fpga=fpga_flow`.

    Returns:
        The choice, for use as the target of `needs`.

    Raises:
        UsageError: The choice has no branches. Zest reports this when it loads the Zestfile.

    Examples:
        ```python
        def flow(impl=needs(choose("target", fpga=fpga_flow, asic=asic_flow, default="fpga"))):
            ...
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#choosing-a-dependency-from-a-parameter.
    """
    return ChooseDecl(param, default, **branches)


class _StaticSources:
    """What a static source needs from the settings, which a worker is given with its work item."""

    output_dir: ClassVar[str] = DEFAULT_OUTPUT_DIR
    """The `output-dir` setting, which decides the directories `**` doesn't enter."""


def use_output_dir(output_dir: str) -> None:
    """Set the `output-dir` setting that static sources skip the output directories of.

    The invoker resolves the setting once and sends it with each work item, so that a worker doesn't read
    settings files or execute the root Zestfile to evaluate a source.

    Args:
        output_dir: The `output-dir` setting, as `Settings.output_dir` gives it.
    """
    _StaticSources.output_dir = output_dir


def static_paths(
    patterns: Sequence[str | os.PathLike[str]],
    allow_empty: bool = False,
    exclude: Sequence[str | os.PathLike[str]] = (),
    owner: str | None = None,
) -> list[Path]:
    """List the files that the arguments of a static source name, as absolute paths (see `frontend.globbing`).

    Relative patterns start at the working directory, which is the directory of the Zestfile that owns the
    source, or the project root for a source no Zestfile owns.

    Args:
        patterns: File names and globs, in the order their files are listed.
        allow_empty: Accept a glob that matches nothing.
        exclude: Names and globs whose files are left out.
        owner: The module name of the Zestfile that owns the source. `**` doesn't go into the output locations
            its declarations and the `output-dir` setting (`use_output_dir`) give. None for a source no Zestfile owns.

    Returns:
        The files, in the order of `patterns`.

    Raises:
        TaskFailed: a name that isn't a file, or a glob that matches nothing and isn't allowed to.
    """
    # Deferred because zest.frontend.loader imports this module.
    from zest.frontend import loader

    skip = loader.owner_locations(owner, _StaticSources.output_dir)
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
    """Make the function that evaluates a static source, named after its patterns.

    Args:
        patterns: The source's file names and globs.
        allow_empty: Accept a glob that matches nothing.
        exclude: Names and globs whose files are left out.
        owner: The module name of the Zestfile that owns the source, or None.

    Returns:
        A function without parameters that returns the files, as `static_paths` does.
    """

    def static_source() -> list[Path]:
        """Find the files of the static source.

        Returns:
            The files, as `static_paths` lists them.

        Raises:
            TaskFailed: A name isn't a file, or a glob matches nothing and isn't allowed to.
        """
        return static_paths(patterns, allow_empty, exclude, owner)

    shown = ", ".join(repr(os.fspath(p)) for p in patterns)
    static_source.__name__ = static_source.__qualname__ = f"source({shown})"
    return static_source


def _exclusions(exclude: object) -> tuple[str | os.PathLike[str], ...]:
    """Read the `exclude` argument of a static source.

    A set or a dict is refused because it has no order.

    Args:
        exclude: What the Zestfile passed as `exclude`.

    Returns:
        The names and globs as a tuple; empty when `exclude` is None.

    Raises:
        TypeError: `exclude` isn't a list or tuple of names and globs.
    """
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
    """Declare a source: an input that is evaluated on every invocation, isn't cached, and is hidden.

    Tasks that depend on a source rerun only when its result changes. `@source` on a function makes a dynamic
    source, whose result is the function's return value. `source("a.toml", "dir/*.yaml")` makes a static source,
    whose result is the list of absolute `Path`s that its file names and globs match.

    In a static source, a `str` with `*` or `?` is a glob and any other `str` is a file name, and a `Path` is
    always a file name. Relative patterns start at the directory of the Zestfile that owns the source. A name
    that doesn't exist, a directory, and a glob that matches no file are errors when the source is evaluated,
    unless `allow_empty=True` allows the glob to match nothing. A source has no `Out`, `@creates`, `@modifies`,
    `@cached`, `@test` or interactive run.

    Args:
        *args: A function (`@source`), or the file names and globs of a static source.
        allow_empty: Accept a glob that matches nothing. Static sources only.
        exclude: A list of names and globs, with the same rules as `args`, whose files the source leaves out;
            `exclude=["vendor/**"]` leaves out everything below `vendor`. Static sources only.

    Returns:
        The source, which tasks use with `needs`.

    Raises:
        TypeError: `allow_empty` or `exclude` on a dynamic source, an argument that isn't a function, a name or
            a glob, or an `exclude` that isn't a list of names and globs.

    Examples:
        ```python
        # A static source: files and globs, relative to this Zestfile.
        configs = source("config.toml", "configs/*.yaml")
        rtl = source("**/*.sv", exclude=["vendor/**", "rtl/old_*.sv"])

        # A dynamic source: a function, evaluated on every invocation.
        @source
        def tool_version() -> str:
            return sh("synth-tool --version", quiet=True).out
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#sources.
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
    """Declare the paths a task writes at fixed places in the source tree, relative to its Zestfile.

    Use it for the few outputs that have to live at a fixed place, such as generated files that other tools look
    for. A path can use the task's parameters. Several paths, and several uses of the decorator, add up. A task
    with `@creates` is cached.

    Args:
        *paths: The paths, as strings. Each can contain `{parameter}` fields.

    Returns:
        A decorator that adds the paths to a task function.

    Raises:
        TypeError: A path isn't a string, or the decorator is applied to something that isn't a task function.

    Examples:
        ```python
        @creates("src/generated/{block}_regs.svh")
        def regs(block: str, spec: Path = Path("spec/regs.yaml")):
            ...
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#creates.
    """
    for path in paths:
        if not isinstance(path, str):
            raise TypeError(f"@creates takes paths as strings, not {type(path).__name__}")

    def apply(fn: object) -> TaskDecl:
        """Add the paths to a task.

        Args:
            fn: The task function or task.

        Returns:
            The task.

        Raises:
            TypeError: `fn` isn't a task function.
        """
        task = _task_of(fn, "creates")
        task.creates = (*task.creates, *paths)
        return task

    return apply


def modifies(*patterns: str) -> Callable[[object], TaskDecl]:
    """Declare the files a task edits in place, relative to its Zestfile.

    Zest records the content of the matching files before and after each run, and restores the recorded
    state instead of running the task again when the files match one it has seen. A change is therefore
    applied at most once per file state. A task that has to apply every time, such as bumping a version
    number, should be `@always`.

    A task that is skipped because its files already have the change gives its dependants the return value of
    the run that made the change. When the cache has evicted that run's entry, they see `None` instead.

    Args:
        *patterns: Globs of the files the task edits, as strings. A name that is a directory is an error; name its
            files with a glob.

    Returns:
        A decorator that adds the patterns to a task function.

    Raises:
        TypeError: A pattern isn't a string, or the decorator is applied to something that isn't a task function.

    Examples:
        ```python
        @modifies("rtl/**/*.sv")
        def fmt():
            sh("formatter --in-place rtl")
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#modifies.
    """
    for pattern in patterns:
        if not isinstance(pattern, str):
            raise TypeError(f"@modifies takes patterns as strings, not {type(pattern).__name__}")

    def apply(fn: object) -> TaskDecl:
        """Add the patterns to a task.

        Args:
            fn: The task function or task.

        Returns:
            The task.

        Raises:
            TypeError: `fn` isn't a task function.
        """
        task = _task_of(fn, "modifies")
        task.modifies = (*task.modifies, *patterns)
        return task

    return apply


def uses(**amounts: int | types.FunctionType) -> Callable[[object], TaskDecl]:
    """Declare what a task uses while it runs, so that Zest only runs as many tasks at once as there is room for.

    Each task uses one CPU unless it says otherwise. `cpus` is counted against the CPUs the local machine
    gives (the `cpus` setting) and against the executor that runs the task. Every other name means nothing to
    Zest and is only counted: against a pool declared with `pools(...)`, and against what an executor or the
    `local-resources` setting lists. A task that uses more CPUs than an executor has runs alone on it. A
    task that uses more of any other resource than every executor in use can give is an error before anything
    runs.

    An amount can be a function of the task's parameters, which Zest calls once the parameters are known.
    Several uses of the decorator add resources; the last amount given for a name wins.

    Args:
        **amounts: The amount of each resource, as a whole number of at least 0 or a function. A function takes
            parameters of the task by name and returns a whole number.

    Returns:
        A decorator that adds the amounts to a task function.

    Raises:
        TypeError: An amount isn't a whole number or a function, or the decorator is applied to something that
            isn't a task function.
        ValueError: An amount is negative.

    Examples:
        ```python
        @uses(cpus=8, mem_gb=32, licence_a=1)
        def place_and_route(...):
            ...

        @uses(cpus=lambda jobs: jobs)
        def synth(top: str, jobs: Unkeyed[int] = 8, *, out: Out):
            ...
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#parallel-jobs.
    """
    for name, amount in amounts.items():
        if isinstance(amount, types.FunctionType):
            continue
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise TypeError(f"@uses takes `{name}` as a whole number or a function, not {type(amount).__name__}")
        if amount < 0:
            raise ValueError(f"@uses takes `{name}` as a number of at least 0, not {amount}")

    def apply(fn: object) -> TaskDecl:
        """Add the amounts to a task.

        Args:
            fn: The task function or task.

        Returns:
            The task.

        Raises:
            TypeError: `fn` isn't a task function.
        """
        task = _task_of(fn, "uses")
        task.uses = (*(u for u in task.uses if u[0] not in amounts), *amounts.items())
        return task

    return apply


def pools(**limits: int) -> None:
    """Declare limited resources that every executor shares, such as a tool licence.

    The limit applies to the tasks of the Zestfile that declares the pool, and the amount in use is counted
    across the whole invocation: a task that uses the pool (`@uses(licence_a=1)`) only starts if that keeps
    the amount in use at or below the limit. A task of an included Zestfile that uses a pool its own
    Zestfile doesn't declare takes the limit from the Zestfile that includes it. Call it at the top level of a
    Zestfile.

    Args:
        **limits: The limit of each pool, as a whole number of at least 0.

    Raises:
        TypeError: A limit isn't a whole number.
        ValueError: A limit is negative.
        UsageError: It is called outside the top level of a Zestfile.

    Examples:
        ```python
        pools(licence_a=4)
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#parallel-jobs.
    """
    for name, limit in limits.items():
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError(f"pools() takes `{name}` as a whole number, not {type(limit).__name__}")
        if limit < 0:
            raise ValueError(f"pools() takes `{name}` as a number of at least 0, not {limit}")
    owner = ownership.current_owner()
    if owner is None:
        raise UsageError("`pools(...)` has to be called at the top level of a Zestfile, which owns the pools")
    vars(sys.modules[owner]).setdefault(POOLS, {}).update(limits)


class ExecutorDecl(NamedTuple):
    """An executor a Zestfile declares with `executor(...)`."""

    name: str
    """The name tasks and `--on` refer to it by."""
    submit: str | None
    """The command template that submits a task and waits for it to end; None for an executor written in Python."""
    interactive: str | None
    """The command template for interactive runs; None when the template executor has none."""
    farm: object | None
    """The Python object whose `submit` starts a job; None for a template executor."""
    max_jobs: int | None
    """The most tasks the executor runs at once; None for no limit of its own."""
    resources: tuple[tuple[str, int], ...]
    """What the executor has, as (resource, amount) pairs. A resource that isn't listed is unlimited on it."""

    @property
    def has_interactive(self) -> bool:
        """Whether the executor can run an interactive task: it has an interactive template or `submit_interactive`."""
        if self.farm is None:
            return self.interactive is not None
        return callable(getattr(self.farm, "submit_interactive", None))


def executor(
    name: str,
    farm: object | None = None,
    *,
    submit: str | None = None,
    interactive: str | None = None,
    max_jobs: int | None = None,
    **resources: int,
) -> None:
    """Declare an executor: a place that runs tasks, such as a compute farm.

    An executor is a command template or an object written in Python. A template has `{command}` for the
    command that runs the task, and a placeholder for each resource of the task's `@uses`, such as `{cpus}`
    (1 for a task without `@uses`). Zest runs the submit command, which has to wait until the job has ended,
    and reads the job's result from the shared filesystem. A Python executor has `submit(command, resources)`,
    which starts a job and returns an object with `wait()` (blocks until the job ends and returns its exit
    code) and `cancel()`; it may also have `submit_interactive` and `close()`. Zest calls `wait` from a thread
    for each job and every other method from one thread. Call it at the top level of the project's Zestfile.

    Args:
        name: The executor's name, which `@runs_on` and `--on` use. `local` is built in and can't be declared.
        farm: The object of a Python executor.
        submit: The command template of a template executor, which submits one job per task and waits for it.
        interactive: The command template for interactive runs. Without one, interactive runs are local.
        max_jobs: The most tasks the executor has at once.
        **resources: What the executor has, such as `cpus=64, mem_gb=256`. Zest only gives it tasks that fit in
            what is left, and a resource that isn't listed is unlimited on it.

    Raises:
        TypeError: Both or neither of `farm` and `submit` are given, `farm` has no `submit` method,
            `interactive` is given with `farm`, or `max_jobs` or an amount isn't a whole number.
        ValueError: `max_jobs` is less than 1, or an amount is negative.
        UsageError: The name isn't text, is empty, is `local` or `all`, or has a comma or whitespace, which `--on`
            can't select; a template has no `{command}` or isn't valid; or it is called outside the top level of a
            Zestfile.

    Examples:
        ```python
        executor("farm",
                 submit="farm-submit --cpus {cpus} --mem {mem_gb}G --wait -- {command}",
                 interactive="farm-submit --interactive --cpus {cpus} -- {command}",
                 max_jobs=500)
        executor("bighost", submit="ssh bighost {command}", cpus=64, mem_gb=256)
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#compute-farms.
    """
    _check_executor_name(name)
    if (farm is None) == (submit is None):
        raise TypeError('executor() takes a command template (`submit="..."`) or a Python object, not both or neither')
    if farm is not None and not callable(getattr(farm, "submit", None)):
        raise TypeError("an executor object needs a `submit(command, resources)` method")
    if farm is not None and interactive is not None:
        raise TypeError("`interactive=` is a command template; a Python executor has `submit_interactive` instead")
    if max_jobs is not None and (isinstance(max_jobs, bool) or not isinstance(max_jobs, int)):
        raise TypeError(f"executor() takes `max_jobs` as a whole number, not {type(max_jobs).__name__}")
    if max_jobs is not None and max_jobs < 1:
        raise ValueError(f"executor() takes `max_jobs` as a number of at least 1, not {max_jobs}")
    for resource, amount in resources.items():
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise TypeError(f"executor() takes `{resource}` as a whole number, not {type(amount).__name__}")
        if amount < 0:
            raise ValueError(f"executor() takes `{resource}` as a number of at least 0, not {amount}")
    for template in (submit, interactive):
        if template is not None and "command" not in template_fields(template):
            raise UsageError(
                f"the command template {template!r} of executor `{name}` has no `{{command}}`, so it can't run the "
                "task\nput `{command}` where the command that runs the task goes"
            )
    owner = ownership.current_owner()
    if owner is None:
        raise UsageError("`executor(...)` has to be called at the top level of a Zestfile")
    declared = ExecutorDecl(name, submit, interactive, farm, max_jobs, tuple(resources.items()))
    vars(sys.modules[owner]).setdefault(EXECUTORS, {})[name] = declared


def _check_executor_name(name: object) -> None:
    """Check that `--on` and `@runs_on` can select an executor of this name.

    Args:
        name: The name given to `executor`.

    Raises:
        UsageError: The name isn't text, is empty, is `local` or `all`, or has a comma or whitespace.
    """
    if not isinstance(name, str) or not name:
        raise UsageError(f"the name of an executor has to be text that isn't empty, not {name!r}")
    if name == LOCAL_EXECUTOR:
        raise UsageError(f"`{LOCAL_EXECUTOR}` is the executor that runs tasks on this machine, so it can't be declared")
    if name == ALL_EXECUTORS:
        raise UsageError(f"`{ALL_EXECUTORS}` stands for every executor in `--on`, so it can't be declared")
    if "," in name or any(c.isspace() for c in name):
        raise UsageError(
            f"the name of an executor can't have a comma or whitespace, because `--on` couldn't select {name!r}\n"
            "choose a name such as `farm` or `big-host`"
        )


def runs_on(*names: str, required: bool = False) -> Callable[[object], TaskDecl]:
    """Set the executors a task runs on by default.

    Tasks run locally unless they say otherwise. The `executor` setting (`--on`) replaces the default for an
    invocation, unless the task is `required`. A task goes to the first executor in its list that has room for
    what it uses.

    Args:
        *names: The executors, in order of preference. At least one.
        required: Run only on these executors, whatever `--on` says. It is an error before anything runs when
            none of them is in use.

    Returns:
        A decorator that sets the task's executors.

    Raises:
        TypeError: No name is given, a name isn't text, or the decorator is applied to something that isn't a task
            function.

    Examples:
        ```python
        @runs_on("farm")
        def synth(top: str, *, out: Out): ...

        @runs_on("farm", required=True)
        def sign_off(): ...
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#compute-farms.
    """
    if not names or not all(isinstance(n, str) for n in names):
        raise TypeError('@runs_on takes the names of executors, such as `@runs_on("farm")`')

    def apply(fn: object) -> TaskDecl:
        """Set the executors of a task.

        Args:
            fn: The task function or task.

        Returns:
            The task.

        Raises:
            TypeError: `fn` isn't a task function.
        """
        task = _task_of(fn, "runs_on")
        task.runs_on = names
        if required:
            task.flags |= ir.Flag.REQUIRED
        return task

    return apply


def interactive(fn: object) -> TaskDecl:
    """Mark a task as interactive: it has the terminal to itself and is always run, never cached.

    Args:
        fn: The task function.

    Returns:
        The task, so decorators stack.

    Raises:
        TypeError: `fn` isn't a task function.

    Examples:
        ```python
        @interactive
        def waves():
            sh("wave-viewer")
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#interactive-tasks.
    """
    task = _task_of(fn, "interactive")
    task.flags |= ir.Flag.INTERACTIVE
    return task


def settings(**values: object) -> None:
    """Set Zest's own settings for the whole project, such as the size the cache is kept under.

    Only the Zestfile at the project root is read for settings. A flag, an environment variable or a
    `zest.local.toml` that sets the same setting wins over it, and it wins over `[tool.zest]` in
    `pyproject.toml`. A setting is written with underscores, `cache_size`, where `pyproject.toml` has `cache-size`.
    Sizes are written like `"500MB"` or `"20GB"`, and a plain number means bytes. Call it at the top level of a
    Zestfile.

    Args:
        **values: The value of each setting: `cache_size`, `cpus`, `executor`, `local_resources`, `output_dir`
            or `scratch_dir`. A name that isn't a setting is reported when the settings are read.

    Raises:
        UsageError: It is called outside the top level of a Zestfile.

    Examples:
        ```python
        settings(cache_size="20GB", cpus=8)
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#settings.
    """
    owner = ownership.current_owner()
    if owner is None:
        raise UsageError("`settings(...)` has to be called at the top level of a Zestfile")
    vars(sys.modules[owner]).setdefault(SETTINGS, {}).update(values)


def presets(**named: Mapping[str, object]) -> None:
    """Declare named sets of parameter values, which `--preset <name>` applies.

    A preset sets a parameter of the tasks of the Zestfile that declares it, and of the tasks that Zestfile's
    tasks depend on, the way a `key=value` on the command line does, except that a `key=value` wins over it.
    A preset wins over `zest.local.toml` and over the default in the code. Call it at the top level of a
    Zestfile.

    Args:
        **named: The values of each preset, by the preset's name. A value written as text is read with the
            parameter's type, as it would be on the command line.

    Raises:
        TypeError: A preset isn't a mapping from parameter names to values.
        UsageError: It is called outside the top level of a Zestfile.

    Examples:
        ```python
        presets(
            small=dict(width=8, depth=4),
            large=dict(width=64, depth=32),
        )
        ```
        ```console
        $ zest synth --preset small width=16
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#presets-and-personal-defaults.
    """
    for name, values in named.items():
        if not isinstance(values, Mapping):
            raise TypeError(f"presets() takes `{name}` as a mapping from parameter names to values, e.g. dict(width=8)")
    owner = ownership.current_owner()
    if owner is None:
        raise UsageError("`presets(...)` has to be called at the top level of a Zestfile")
    vars(sys.modules[owner]).setdefault(PRESETS, {}).update({n: dict(v) for n, v in named.items()})


def always(fn: object) -> TaskDecl:
    """Mark a task as not cached, even if it produces files.

    Use it for utility tasks and tasks that fetch something. An `@always` task only reruns itself: the tasks
    that depend on it rerun only if its result changes.

    Args:
        fn: The task function.

    Returns:
        The task, so decorators stack.

    Raises:
        TypeError: `fn` isn't a task function.

    Examples:
        ```python
        @always
        def fetch_models(*, out: Out):
            sh("fetch-tool models", cwd=out)
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#which-tasks-are-cached.
    """
    task = _task_of(fn, "always")
    task.flags |= ir.Flag.ALWAYS
    return task


def test(fn: object) -> TaskDecl:
    """Mark a task as a test.

    A test is cached: it is skipped while its inputs haven't changed and it last passed. The pytest plugin
    reports each test as it finishes, and a test that sweeps one of its own parameters appears once per point.

    Args:
        fn: The task function.

    Returns:
        The task, so decorators stack.

    Raises:
        TypeError: `fn` isn't a task function.

    Examples:
        ```python
        @test
        def sim_passes(seed: int = each(range(100)), result=needs(sim)):
            if not result.passed:
                raise TaskFailed(result.summary)
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#tests.
    """
    task = _task_of(fn, "test")
    task.flags |= ir.Flag.TEST | ir.Flag.CACHED
    return task


class Mark(NamedTuple):
    """A mark that `mark` recorded on a task: a name and the arguments given to it."""

    name: str
    """The mark's name, such as `nightly`."""
    args: tuple[object, ...] = ()
    """The positional arguments of the mark."""
    kwargs: tuple[tuple[str, object], ...] = ()
    """The keyword arguments of the mark, as (name, value) pairs in the order given."""


class MarkDecorator:
    """One mark that is ready to be applied to a task, or given arguments first.

    Calling it with a task or task function applies the mark. Calling it with anything else returns a decorator
    for the same mark with those arguments added.

    Examples:
        ```python
        @mark.nightly
        @test
        def long_regression(): ...

        @mark.timeout(600)
        @test
        def slow_check(): ...
        ```
    """

    __slots__ = ("mark",)

    def __init__(self, mark: Mark) -> None:
        """Wrap a mark.

        Args:
            mark: The mark to apply.
        """
        self.mark = mark

    def __call__(self, *args: object, **kwargs: object) -> Any:  # noqa: ANN401 -- a task, or another decorator
        """Apply the mark to a task, or add arguments to the mark.

        Args:
            *args: A single task or task function to mark; or arguments for the mark.
            **kwargs: Keyword arguments for the mark.

        Returns:
            The task, when called with only a task or task function. Otherwise a decorator for the mark with the
            arguments added.
        """
        if len(args) == 1 and not kwargs and isinstance(args[0], TaskDecl | types.FunctionType):
            task = _task_of(args[0], self.mark.name)
            task.marks.insert(0, self.mark)
            return task
        return MarkDecorator(
            Mark(self.mark.name, (*self.mark.args, *args), (*self.mark.kwargs, *kwargs.items())),
        )

    def __repr__(self) -> str:
        """The mark in the form it is written."""
        return f"mark.{self.mark.name}"


class _Marks:
    """The type of `mark`: any attribute is a decorator that records a mark of that name."""

    __slots__ = ()

    def __getattr__(self, name: str) -> MarkDecorator:
        """Make the decorator for a mark.

        Args:
            name: The mark's name.

        Returns:
            A decorator for the mark.

        Raises:
            AttributeError: The name starts with an underscore.
        """
        if name.startswith("_"):
            raise AttributeError(name)
        return MarkDecorator(Mark(name))


mark = _Marks()
"""Records marks on tasks without importing pytest: `@mark.nightly` or `@mark.timeout(600)`.

The pytest plugin gives each test's pytest item the marks recorded here, so `pytest -m nightly` selects the marked
tests. A mark doesn't change what a task does, and isn't part of its cache key.

Examples:
    ```python
    from zest import mark, test

    @mark.nightly
    @test
    def long_regression(): ...
    ```

See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#running-tests-with-pytest.
"""


def cached(
    fn: object = None,
    *,
    local: Sequence[str] = (),
    version: object = None,
    fingerprint: types.FunctionType | None = None,
) -> TaskDecl | Callable[[object], TaskDecl]:
    """Mark a task as cached: it is skipped when its inputs haven't changed since it last succeeded.

    A task that takes `Out` or uses `@creates` or `@modifies` is cached without this decorator. Use it for a
    task that produces nothing but is worth skipping, such as a lint or a long check. Write it bare (`@cached`)
    or with arguments (`@cached(version=2)`).

    Args:
        fn: The task function, when the decorator is written without arguments.
        local: Patterns of files below the task's `Out` directory that stay in the output directory and aren't
            copied into the cache. A cache hit then needs those files to be intact, or the task reruns. A
            restore that would remove one stops with an error unless `--force` is given.
        version: A number or other value that is part of the task's inputs. Changing it makes the task rerun.
        fingerprint: A function from an output file to the bytes that stand for it when results are compared,
            such as one that strips a timestamp. The files themselves are stored and restored unchanged.

    Returns:
        The task, or a decorator when `fn` is None.

    Raises:
        TypeError: The decorator is applied to something that isn't a task function.

    Examples:
        ```python
        @cached(version=2)
        def lint(files=needs(source("rtl/**/*.sv"))):
            sh(t"linter {files}")

        @cached(fingerprint=_strip_timestamps)
        @creates("src/generated/{block}_regs.svh")
        def regs(block: str, spec: Path = Path("spec/regs.yaml")):
            ...
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#which-tasks-are-cached.
    """

    def apply(f: object) -> TaskDecl:
        """Mark a task as cached with the decorator's arguments.

        Args:
            f: The task function or task.

        Returns:
            The task.

        Raises:
            TypeError: `f` isn't a task function.
        """
        task = _task_of(f, "cached")
        task.flags |= ir.Flag.CACHED
        task.local = tuple(local)
        task.version = version
        task.fingerprint = fingerprint
        return task

    return apply if fn is None else apply(fn)


class ParameterDecl:
    """A shared parameter: a function that turns a command-line value into the value tasks receive.

    Attributes:
        fn: The function the Zestfile defined.
        name: The function's name, which is the name of the parameter.
        choices: A function that lists the accepted values, or None.
        definition: Filled in by `frontend.values` when the signature is first read; None before.
        owner: The module name of the Zestfile that defined it, or None.
    """

    def __init__(self, fn: types.FunctionType, choices: Callable[[], Iterable[object]] | None = None) -> None:
        """Wrap a function as a shared parameter.

        Args:
            fn: The function the Zestfile defined.
            choices: A function that lists the accepted values, or None.
        """
        self.fn = fn
        self.name = fn.__name__
        self.choices = choices
        self.definition = None  # read lazily by `frontend.values`
        self.owner = ownership.current_owner()
        self.__doc__ = fn.__doc__

    def __call__(self, *args: object, **kwargs: object) -> object:
        """Call the function directly with the given arguments.

        Args:
            *args: Positional arguments for the function.
            **kwargs: Keyword arguments for the function.

        Returns:
            What the function returns.
        """
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        """The parameter's name in angle brackets."""
        return f"<parameter {self.name}>"


def parameter(
    fn: types.FunctionType | None = None, *, choices: Callable[[], Iterable[object]] | None = None
) -> ParameterDecl | Callable[[types.FunctionType], ParameterDecl]:
    """Define a parameter once for every task of the Zestfile that has a parameter of that name.

    The function takes one argument, which Zest reads from the command line using that argument's type
    hint and default. What the function returns is the value tasks receive. The function's docstring is shown
    by `zest` and `--help`. An exception the function raises is reported as a usage error with its message.

    Args:
        fn: The function, when the decorator is written without arguments.
        choices: A function that lists the accepted values, for choices that can't be a `Literal` because they
            depend on the project's contents. Tab completion, "did you mean" errors and listings use them. It
            runs whenever the choices are shown, so keep it cheap.

    Returns:
        The parameter, or a decorator when `fn` is None.

    Raises:
        UsageError: The function doesn't take exactly one argument. Zest reports this when it first needs the
            parameter.

    Examples:
        ```python
        @parameter
        def board(name: Literal["small", "large"] = "small") -> Board:
            '''Target board.'''
            board = BOARDS[name]
            if not board.is_available():
                raise ValueError(f"{name} isn't available on this machine")
            return board

        @parameter(choices=lambda: _list_top_modules())
        def top(name: str = "soc") -> str:
            '''Top-level module.'''
            return name
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#shared-parameters-parameter.
    """
    if fn is not None:
        return ParameterDecl(fn, choices)
    return lambda f: ParameterDecl(f, choices)
