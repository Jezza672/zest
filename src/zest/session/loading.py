"""Finds the project and its Zestfiles and loads them.

See wiki Architecture §1, *Lifecycle of an invocation*.

`locate_project` returns the `Project` a command works in, and `load` returns the `Zestfiles` of that project: their
task specs, and the callbacks that convert values and call `each` functions. Nothing here touches `.zest/`, so
commands that stop after loading use these without the executor or the state layer.
"""

import difflib
import os
from typing import NamedTuple

from zest.core.errors import UsageError
from zest.core.ir import TaskSpec
from zest.core.resources import PoolLimits
from zest.frontend import loader, locate, lower
from zest.frontend.callbacks import Callbacks
from zest.frontend.loader import LoadedZestfile
from zest.session.ports import CommandLine


class Project(NamedTuple):
    """Where a command works: its directory, the nearest Zestfile and the project root."""

    cwd: str
    """The directory `zest` runs in, after `-C`."""
    zestfile: str | None
    """The nearest Zestfile at or above `cwd`, where tasks given without a path are looked up. None when there
    is none and every task is given with a path."""
    root: str
    """The project root, which owns `.zest/`."""


def relative(path: str, start: str) -> str:
    """Show `path` relative to a directory.

    Args:
        path: The path to show.
        start: The directory to show it from.

    Returns:
        The relative path, or `path` itself when there is no relative form (another drive).
    """
    try:
        return os.path.relpath(path, start)
    except ValueError:
        return path


def typed_task(project: Project, zestfile: str, name: str) -> str:
    """Name a task the way it is typed on the command line.

    Args:
        project: The project the command works in.
        zestfile: The absolute path of the Zestfile that defines the task.
        name: The task's name.

    Returns:
        The name when the task is in the nearest Zestfile, otherwise `<directory>:<name>` with the directory
        relative to the working directory.
    """
    if zestfile == project.zestfile:
        return name
    return f"{os.path.relpath(os.path.dirname(zestfile), project.cwd)}:{name}"


def locate_project(args: CommandLine, cwd: str) -> Project:
    """Find the Zestfile and the project root a command works in.

    Args:
        args: The parsed command line. A task given as `path:task` names its own Zestfile, which decides the
            project root.
        cwd: The directory the command runs in.

    Returns:
        The located project.

    Raises:
        UsageError: There is no Zestfile in `cwd` or above it, and no task names one.
    """
    nearest = locate.nearest_zestfile(cwd)
    first = None
    for path, _ in args.tasks:
        if path is not None:
            first = locate.zestfile_at(path, cwd)
            break
    first = first or nearest
    if first is None:
        raise UsageError(
            f"no Zestfile.py in {cwd} or any directory above it\n"
            "create a Zestfile.py, or name one with `zest path/to/dir:task`"
        )
    return Project(cwd, nearest, locate.project_root(first))


class Zestfiles:
    """The Zestfiles a command loaded, as task specs and the callbacks that need Python."""

    def __init__(
        self,
        project: Project,
        callbacks: Callbacks,
        files: dict[str, LoadedZestfile],
        public: dict[str, dict[str, TaskSpec]],
        linked: dict[str, TaskSpec],
    ) -> None:
        """Gather loaded Zestfiles.

        Args:
            project: The project the Zestfiles belong to.
            callbacks: The frontend's answers to the core's questions, which hold the Zestfiles' declarations.
            files: Each loaded Zestfile, by path.
            public: The tasks each Zestfile names, by Zestfile path and then name.
            linked: The specs of tasks and sources that links reach without a public name, by key.
        """
        self.project = project
        self.callbacks = callbacks
        self.files = files
        self.public = public
        self.linked = linked
        self.pools = PoolLimits({path: loaded.pools for path, loaded in files.items()}, {})
        """The limits of the pools the Zestfiles declare. Every loaded Zestfile is named on its own, none through
        an include, so each takes its limits from itself."""
        found = {spec.table_key: spec for specs in public.values() for spec in specs.values()}
        self.specs = {**linked, **found}
        """Every loaded task spec, by key. A task's key is the id of the task its Zestfile binds to the
        spec's name, which is the spec's `id` except for an alias made with `bind`."""

    def nearest_loaded(self) -> LoadedZestfile | None:
        """Find the loaded nearest Zestfile; None when the project has none and every task is given with a path."""
        zestfile = self.project.zestfile
        return self.files[zestfile] if zestfile else None

    def default_specs(self) -> dict[str, TaskSpec]:
        """List the tasks the nearest Zestfile names, by name; empty when the project has no nearest Zestfile."""
        zestfile = self.project.zestfile
        return self.public[zestfile] if zestfile else {}

    def specs_for(self, tasks: list[tuple[str | None, str]]) -> list[TaskSpec]:
        """Find the specs of tasks as they were typed.

        Args:
            tasks: Each task as (Zestfile path or None, name).

        Returns:
            The specs, in the order of `tasks`.

        Raises:
            UsageError: A name is no task of its Zestfile.
        """
        return [self._resolve(path, name) for path, name in tasks]

    def wanted(self, tasks: list[tuple[str | None, str]]) -> list[tuple[str, TaskSpec]]:
        """Find the requested tasks, each once, with the name as it was typed.

        Args:
            tasks: The tasks the command line names, as (Zestfile path or None, name).

        Returns:
            Each distinct spec with its typed name, in command-line order.

        Raises:
            UsageError: A name is no task of its Zestfile.
        """
        found: list[tuple[str, TaskSpec]] = []
        for (path, name), spec in zip(tasks, self.specs_for(tasks), strict=True):
            if all(spec != seen for _, seen in found):
                found.append((f"{path}:{name}" if path is not None else name, spec))
        return found

    def typed_name(self, spec: TaskSpec) -> str:
        """Name a task the way it is typed on the command line.

        Args:
            spec: The task.

        Returns:
            Its name when it is in the nearest Zestfile, otherwise `<directory>:<name>` with the directory relative to
            the working directory.
        """
        return typed_task(self.project, spec.locator.zestfile, spec.name)

    def _resolve(self, path: str | None, name: str) -> TaskSpec:
        """Find the spec of one task as typed.

        Args:
            path: The directory before the colon, None when the task is named without one.
            name: The task's name.

        Returns:
            The task's spec.

        Raises:
            UsageError: Its Zestfile has no such task.
        """
        zestfile = locate.zestfile_at(path, self.project.cwd) if path is not None else self.project.zestfile
        specs = self.public.get(zestfile, {})
        if name in specs:
            return specs[name]
        raise UsageError(_unknown_task(name, specs))


def load(project: Project, args: CommandLine) -> Zestfiles:
    """Execute the Zestfiles a command needs and collect their declarations.

    Args:
        project: The located project.
        args: The parsed command line. The nearest Zestfile and every Zestfile a task is given from are loaded.

    Returns:
        The loaded Zestfiles.
    """
    callbacks = Callbacks(project.cwd)
    paths = []
    if project.zestfile is not None:
        paths.append(project.zestfile)
    for path, _ in args.tasks:
        if path is not None:
            paths.append(locate.zestfile_at(path, project.cwd))
    files: dict[str, LoadedZestfile] = {}
    public: dict[str, dict[str, TaskSpec]] = {}
    linked: dict[str, TaskSpec] = {}
    for path in paths:
        if path in files:
            continue
        loaded = loader.load(project.root, path)
        files[path] = loaded
        lowered = lower.lower(loaded, callbacks, project.root)
        public[path] = lowered.public
        for key, spec in lowered.linked.items():
            linked.setdefault(key, spec)
    return Zestfiles(project, callbacks, files, public, _separate_names(linked, project.cwd))


def _separate_names(linked: dict[str, TaskSpec], cwd: str) -> dict[str, TaskSpec]:
    """Tell apart two sources that no name reaches and that would be shown alike.

    An example is `source('config.toml')` in two Zestfiles. The path of the Zestfile that owns each tells them
    apart.

    Args:
        linked: The specs that links reach without a public name, by key.
        cwd: The directory paths are shown relative to.

    Returns:
        The same specs, with a name that is unique among those that would have been shown alike.
    """
    shown: dict[str, list[str]] = {}
    for key, spec in linked.items():
        shown.setdefault(spec.name, []).append(key)
    separated = dict(linked)
    for name, group in shown.items():
        files = {linked[k].locator.zestfile for k in group}
        for key in group:
            spec = linked[key]
            if len(group) == 1:
                new = name
            elif len(files) > 1:
                new = f"{relative(spec.locator.zestfile, cwd)}: {name}"
            else:
                new = spec.locator.name  # alike within one Zestfile: its link path tells them apart
            separated[key] = spec._replace(name=new)
    return separated


def _unknown_task(name: str, specs: dict[str, TaskSpec]) -> str:
    """Word the error for a task name that its Zestfile doesn't define.

    Args:
        name: The name the user gave.
        specs: The tasks the Zestfile defines, by name.

    Returns:
        The message. It names the closest task when there is one, and otherwise says to run `zest` to list the tasks.
    """
    text = f"unknown task `{name}`"
    close = difflib.get_close_matches(name, list(specs), n=1)
    if close:
        return f"{text}. Did you mean `{close[0]}`?"
    return f"{text}\nrun `zest` to list the tasks"
