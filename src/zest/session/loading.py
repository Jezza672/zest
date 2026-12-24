"""Finds the project and its Zestfiles and loads them.

See wiki Architecture §1, *Lifecycle of an invocation*.

`locate_project` returns the `Project` a command works in, and `load` returns the `Zestfiles` of that project: their
task specs, and the callbacks that convert values and call `each` functions. Nothing here touches `.zest/`, so
commands that stop after loading use these without the executor or the state layer.
"""

import difflib
import os
from functools import cached_property
from typing import NamedTuple

from zest.core import expand
from zest.core.errors import UsageError
from zest.core.ir import TaskId, TaskSpec
from zest.core.resources import PoolLimits
from zest.frontend import loader, locate, lower, types, values
from zest.frontend.callbacks import Callbacks
from zest.frontend.declarations import ExecutorDecl
from zest.frontend.loader import LoadedZestfile
from zest.frontend.settings import Settings
from zest.session.placement import ExecutorScopes, Placement, local_capacity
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
        settings: Settings,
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
            settings: The invocation's settings, which hold the output and scratch directories and the limits of
                the local executor.
            included_by: The Zestfile that includes each included Zestfile, by path.
        """
        self.project = project
        self.callbacks = callbacks
        self.files = files
        self.public = public
        self.linked = linked
        self.settings = settings
        self.included_by = included_by or {}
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

    @cached_property
    def executor_scopes(self) -> ExecutorScopes:
        """Find the executors that the project's Zestfiles declare, and what each name means in each Zestfile.

        The Zestfile at the project root is read for them even when the command didn't load it (J11). A name means
        the declaration of the nearest Zestfile that declares it: the task's own, then the Zestfiles that include
        it, then the project root's.

        Returns:
            The executors and the scopes of their names.

        Raises:
            UsageError: The root Zestfile can't be loaded.
        """
        root = os.path.join(self.project.root, locate.ZESTFILE)
        for path in self.files:
            if os.path.realpath(path) == os.path.realpath(root):
                root = path
        declared = {root: dict(loader.declared_executors(self.project.root))}
        for path, loaded in self.files.items():
            if path != root and loaded.executors:
                declared[path] = dict(loaded.executors)
        return ExecutorScopes(declared, self.included_by, root)

    @property
    def executors(self) -> dict[str, ExecutorDecl]:
        """Every executor the project's Zestfiles declare, by key, in order of declaration.

        Raises:
            UsageError: The root Zestfile can't be loaded.
        """
        return self.executor_scopes.executors

    @cached_property
    def placement(self) -> Placement:
        """Find which executors each task may use: the declared executors and the `executor` setting.

        Returns:
            The placement, made once for the invocation.

        Raises:
            UsageError: A setting has the wrong form, or the `executor` setting names an executor that isn't
                declared.
        """
        return Placement(self.executor_scopes, local_capacity(self.settings), self.settings.executor())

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


def project_settings(project: Project, args: CommandLine) -> Settings:
    """Prepare to read the settings of an invocation.

    The invocation makes one and passes it to everything that reads settings, so that each settings file is read once.

    Args:
        project: The located project, whose root holds the settings files.
        args: The parsed command line, whose `-j` sets the CPUs and `--on` the executors.

    Returns:
        The settings. Nothing is read until a setting is asked for.
    """
    flags = {
        name: text for name, key in (("cpus", "jobs"), ("executor", "on")) if (text := args.value(key)) is not None
    }
    return Settings(project.root, flags, os.environ)


def load(project: Project, args: CommandLine, settings: Settings) -> Zestfiles:
    """Execute the Zestfiles a command needs and collect their declarations.

    The Zestfiles that those include are loaded too, each in its own context.

    Args:
        project: The located project.
        args: The parsed command line. The nearest Zestfile and every Zestfile a task is given from are loaded.
            `--preset` names the preset whose values replace the defaults in the code.
        settings: The invocation's settings (`project_settings`).

    Returns:
        The loaded Zestfiles.

    Raises:
        UsageError: A Zestfile can't be loaded, or `--preset` names a preset no loaded Zestfile declares or one
            that sets a parameter no task of its Zestfile takes.
    """
    callbacks = Callbacks(project.cwd)
    paths = []
    if project.zestfile is not None:
        paths.append(project.zestfile)
    for path, _ in args.tasks:
        if path is not None:
            paths.append(locate.zestfile_at(path, project.cwd))
    files: dict[str, LoadedZestfile] = {}
    for path in paths:
        if path not in files:
            files[path] = loader.load(project.root, path)
    tops = list(files.values())
    preset = values.chosen_preset(
        args.value("preset") or "", [*tops, *(inner for top in tops for inner in top.included_files())]
    )
    public: dict[str, dict[str, TaskSpec]] = {}
    linked: dict[str, TaskSpec] = {}
    included_by: dict[str, str] = {}
    lowered: dict[str, lower.LoweredSpecs] = {}
    for loaded in tops:
        specs = _lower_with_includes(loaded, callbacks, project.root, preset, lowered, files, included_by)
        public[loaded.path] = specs.public
        for key, spec in specs.linked.items():
            linked.setdefault(key, spec)
    found = Zestfiles(project, callbacks, files, public, _separate_names(linked, project.cwd), settings, included_by)
    if preset.name:
        _check_preset(preset, found, args)
    return found


def _lower_with_includes(
    loaded: LoadedZestfile,
    callbacks: Callbacks,
    root: str,
    preset: values.Preset,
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
        preset: The chosen preset.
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
        # A link can reach a public task of the included Zestfile that no name of this one gives.
        for spec in specs.public.values():
            linked.setdefault(spec.table_key, spec)
    for name, task in loaded.handed.items():
        owner = next(f for f in loaded.included_files() if f.module_name == task.owner)
        task_name = next(n for n, d in owner.tasks.items() if d is task)
        public[name] = lowered[owner.path].public[task_name]._replace(name=name)
    lowered[loaded.path] = lower.LoweredSpecs(public, linked)
    return lowered[loaded.path]


def _check_preset(preset: values.Preset, zestfiles: Zestfiles, args: CommandLine) -> None:
    """Check that the chosen preset exists and sets only parameters that the invocation's tasks take.

    The tasks are the requested ones and what they depend on, or every loaded task when none is requested.

    Args:
        preset: The chosen preset.
        zestfiles: The loaded Zestfiles.
        args: The parsed command line, which names the requested tasks.

    Raises:
        UsageError: No loaded Zestfile declares the preset, or it sets a parameter that no task of the invocation
            takes.
    """
    if not preset.declared:
        known = sorted({name for f in zestfiles.files.values() for name in f.presets})
        close = types.closest(preset.name, known)
        hint = f" Did you mean `{close[0]}`?" if close else ""
        listed = ", ".join(f"`{n}`" for n in known) or "none"
        raise UsageError(f"no Zestfile defines the preset `{preset.name}`.{hint}\nthe presets are: {listed}")
    requested = [spec.table_key for _, spec in zestfiles.wanted(args.tasks)]
    tasks = expand.reachable(zestfiles.specs, requested) if requested else zestfiles.specs
    taken = {slot.name for spec in tasks.values() for slot in spec.params if slot.settable}
    for path, given in preset.declared.items():
        for name in given:
            if name not in taken:
                close = types.closest(name, sorted(taken))
                hint = f" Did you mean `{close[0]}`?" if close else ""
                raise UsageError(
                    f"the preset `{preset.name}` in {path} sets `{name}`, which no task in this invocation takes.{hint}"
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
