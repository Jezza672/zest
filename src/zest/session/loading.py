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
from zest.core.ir import TaskId, TaskSpec
from zest.core.resources import PoolLimits
from zest.frontend import loader, locate, lower, types
from zest.frontend.callbacks import Callbacks
from zest.frontend.loader import LoadedZestfile
from zest.frontend.settings import Settings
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
        included_by: dict[str, str] | None = None,
    ) -> None:
        """Gather loaded Zestfiles.

        Args:
            project: The project the Zestfiles belong to.
            callbacks: The frontend's answers to the core's questions, which hold the Zestfiles' declarations.
            files: Each loaded Zestfile, by path, the included ones too.
            public: The tasks each Zestfile names, by Zestfile path and then name. A task of an included Zestfile
                is named `<include name>.<task name>`, and one the including Zestfile binds to a name of its own
                by that name.
            linked: The specs of tasks and sources that links reach without a public name, by key.
            included_by: The Zestfile that includes each included Zestfile, by path.
        """
        self.project = project
        self.callbacks = callbacks
        self.files = files
        self.public = public
        self.linked = linked
        self.settings = Settings(project.root, {}, os.environ)
        """The project's settings, which hold the output and scratch directories. The flags that set settings
        are read by the commands that use them."""
        self.pools = PoolLimits({path: loaded.pools for path, loaded in files.items()}, included_by or {})
        """The limits of the pools the Zestfiles declare. A task takes the limit of a pool from the Zestfile that
        owns it, or else from the one that includes that Zestfile."""
        found: dict[TaskId, TaskSpec] = {}
        for specs in public.values():
            for spec in specs.values():
                found.setdefault(spec.table_key, spec)
        self.specs = {**linked, **found}
        """Every loaded task spec, by key. A task's key is the id of the task its Zestfile binds to the
        spec's name, which is the spec's `id` except for an alias made with `bind`. A task that a Zestfile
        reaches under several names has the first of them as its name."""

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
            Its name when the nearest Zestfile names it, otherwise `<directory>:<name>` with the directory relative
            to the working directory and the name the task's own Zestfile gives it.
        """
        nearest = self.default_specs()
        own = nearest.get(spec.name)
        if own is not None and own.table_key == spec.table_key:
            return spec.name
        for name, found in nearest.items():
            if found.table_key == spec.table_key:
                return name
        directory = os.path.relpath(os.path.dirname(spec.locator.zestfile), self.project.cwd)
        return f"{directory}:{spec.locator.name if spec.named else spec.name}"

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

    The Zestfiles that those include are loaded too, each in its own context.

    Args:
        project: The located project.
        args: The parsed command line. The nearest Zestfile and every Zestfile a task is given from are loaded.
            `--preset` names the preset whose values replace the defaults in the code.

    Returns:
        The loaded Zestfiles.

    Raises:
        UsageError: A Zestfile can't be loaded, or `--preset` names a preset no loaded Zestfile declares or one
            that sets a parameter no task of its Zestfile takes.
    """
    callbacks = Callbacks(project.cwd)
    preset = args.value("preset") or ""
    paths = []
    if project.zestfile is not None:
        paths.append(project.zestfile)
    for path, _ in args.tasks:
        if path is not None:
            paths.append(locate.zestfile_at(path, project.cwd))
    files: dict[str, LoadedZestfile] = {}
    public: dict[str, dict[str, TaskSpec]] = {}
    linked: dict[str, TaskSpec] = {}
    included_by: dict[str, str] = {}
    lowered: dict[str, lower.LoweredSpecs] = {}
    for path in paths:
        if path in files:
            continue
        loaded = loader.load(project.root, path)
        files[path] = loaded
        specs = _lower_with_includes(loaded, callbacks, project.root, preset, lowered, files, included_by)
        public[path] = specs.public
        for key, spec in specs.linked.items():
            linked.setdefault(key, spec)
    if preset:
        _check_preset(preset, files, callbacks)
    return Zestfiles(project, callbacks, files, public, _separate_names(linked, project.cwd), included_by)


def _lower_with_includes(
    loaded: LoadedZestfile,
    callbacks: Callbacks,
    root: str,
    preset: str,
    lowered: dict[str, lower.LoweredSpecs],
    files: dict[str, LoadedZestfile],
    included_by: dict[str, str],
) -> lower.LoweredSpecs:
    """Lower a Zestfile and the Zestfiles it includes, each in its own context.

    The tasks of an included Zestfile are named `<include name>.<task name>` in the including one, and a task the
    including Zestfile binds to a name of its own, such as `cbuild = include("cmodel").build`, has that name.

    Args:
        loaded: The Zestfile.
        callbacks: Receives the Python side of the tasks.
        root: The project root.
        preset: The name of the chosen preset; empty when none is chosen.
        lowered: The Zestfiles lowered so far, by path. This adds the Zestfile and the ones it includes.
        files: The loaded Zestfiles by path. This adds the included ones.
        included_by: The Zestfile that includes each included Zestfile, by path. This adds the included ones.

    Returns:
        The specs of the Zestfile, with the included Zestfiles' tasks under their names in it.

    Raises:
        UsageError: A Zestfile can't be lowered.
    """
    if loaded.path in lowered:
        return lowered[loaded.path]
    own = lower.lower(loaded, callbacks, root, preset)
    public = dict(own.public)
    linked = dict(own.linked)
    names = {id(include): name for name, include in loaded.includes.items()}
    for include in loaded.included:
        inner = include.loaded
        files.setdefault(inner.path, inner)
        included_by.setdefault(inner.path, loaded.path)
        specs = _lower_with_includes(inner, callbacks, root, preset, lowered, files, included_by)
        name = names.get(id(include))
        if name is not None:
            for task, spec in specs.public.items():
                public[f"{name}.{task}"] = spec._replace(name=f"{name}.{spec.name}")
        for key, spec in specs.linked.items():
            linked.setdefault(key, spec)
    for name, task in loaded.handed.items():
        owner = next(f for f in loaded.included_files() if f.module_name == task.owner)
        task_name = next(n for n, d in owner.tasks.items() if d is task)
        public[name] = lowered[owner.path].public[task_name]._replace(name=name)
    lowered[loaded.path] = lower.LoweredSpecs(public, linked)
    return lowered[loaded.path]


def _check_preset(preset: str, files: dict[str, LoadedZestfile], callbacks: Callbacks) -> None:
    """Check that the chosen preset exists and sets only parameters that tasks take.

    Args:
        preset: The name given to `--preset`.
        files: The loaded Zestfiles by path.
        callbacks: Holds the parameters of each lowered task.

    Raises:
        UsageError: No loaded Zestfile declares the preset, or one that does sets a parameter that none of its
            tasks takes.
    """
    declaring = [f for f in files.values() if preset in f.presets]
    if not declaring:
        known = sorted({name for f in files.values() for name in f.presets})
        close = types.closest(preset, known)
        hint = f" Did you mean `{close[0]}`?" if close else ""
        listed = ", ".join(f"`{n}`" for n in known) or "none"
        raise UsageError(f"no Zestfile defines the preset `{preset}`.{hint}\nthe presets are: {listed}")
    for loaded in declaring:
        taken = {
            slot.name
            for key, (owner, _) in callbacks.tasks.items()
            if owner.path == loaded.path
            for slot in callbacks.slots[key].values()
            if slot.settable
        }
        for name in loaded.presets[preset]:
            if name not in taken:
                close = types.closest(name, sorted(taken))
                hint = f" Did you mean `{close[0]}`?" if close else ""
                raise UsageError(
                    f"the preset `{preset}` in {loaded.path} sets `{name}`, which no task there takes.{hint}"
                )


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
