"""Executing Zestfiles and collecting what they declare (wiki Architecture §2)."""

import importlib
import os
import re
import sys
import tomllib
from types import ModuleType
from typing import ClassVar

from zest.core import ir, locations
from zest.core.errors import UsageError
from zest.core.locations import DEFAULT_OUTPUT_DIR
from zest.frontend import globbing, importhook, locate, ownership, types
from zest.frontend.declarations import (
    EXECUTORS,
    POOLS,
    PRESETS,
    SETTINGS,
    ChooseDecl,
    EachDecl,
    ExecutorDecl,
    Needs,
    ParameterDecl,
    TaskDecl,
)
from zest.frontend.importhook import ZestfileSource

LOCAL_TOML = "zest.local.toml"
"""The file next to a Zestfile that holds its user's parameter defaults and, under `[tool.zest]`, settings."""

INCLUDED = "__zest_includes__"
"""The attribute of a Zestfile's module that holds the `Include` objects it created."""


class Include:
    """What `include(path)` returns: another Zestfile, whose tasks are its attributes.

    `include("cmodel")` bound to a name `cmodel` makes the tasks of that Zestfile available as `cmodel.build`.
    `include("cmodel").build` is the task itself, which a Zestfile can bind to a name of its own or give to
    `needs(...)`. The included Zestfile is executed when `include` is called, in its own directory and with its
    own `@parameter` definitions.

    Attributes:
        path: The path as the including Zestfile wrote it.
        loaded: The included Zestfile.
        given: The tasks that attribute access gave out, by their `id`, so that the including Zestfile can list
            the ones it binds to a name.
    """

    __slots__ = ("given", "loaded", "path")

    def __init__(self, path: str, loaded: LoadedZestfile) -> None:
        """Wrap an included Zestfile.

        Args:
            path: The path as the including Zestfile wrote it.
            loaded: The included Zestfile.
        """
        self.path = path
        self.loaded = loaded
        self.given: dict[int, TaskDecl] = {}

    def __getattr__(self, name: str) -> TaskDecl | Include:
        """Find a task, or another included Zestfile, that the included Zestfile names.

        Args:
            name: The name the included Zestfile binds at its top level.

        Returns:
            The task, or the `Include` that the name is bound to.

        Raises:
            AttributeError: The included Zestfile has no public task or include of that name.
        """
        if name.startswith("_"):
            raise AttributeError(name)
        found = self.loaded.tasks.get(name) or self.loaded.handed.get(name) or self.loaded.includes.get(name)
        if found is None:
            close = types.closest(name, [*self.loaded.tasks, *self.loaded.handed, *self.loaded.includes])
            hint = f" Did you mean `{close[0]}`?" if close else ""
            raise AttributeError(f"{self.loaded.path} has no task `{name}`.{hint}")
        if isinstance(found, TaskDecl):
            self.given[id(found)] = found
        return found

    def __repr__(self) -> str:
        """Show the path as written."""
        return f"include({self.path!r})"


class _Executing:
    """The paths of the Zestfiles that are being executed now, outermost first, which `include` uses to report a cycle."""

    stack: ClassVar[list[str]] = []


class _Pinned:
    """The Zestfiles whose source a worker was given, which a Zestfile that includes them runs instead of the disk's."""

    paths: ClassVar[set[str]] = set()


class LoadedZestfile:
    """One executed Zestfile and what it declares.

    It holds the module, the digest of its source, the tasks it owns in definition order and its shared parameters by
    name. `bound` holds every task or source it owns that is bound to a name at its top level, names that start with
    `_` included. `pools` holds the limits of the pools it declares.

    `included` holds every `Include` it created, and `includes` the ones it binds to a name, by that name.
    `handed` holds the tasks of included Zestfiles that it binds to a name of its own
    (`cbuild = include("cmodel").build`), by that name. `settings` and `presets` are
    what it gave to `settings(...)` and `presets(...)`, and `local` the parameter defaults of the `zest.local.toml`
    next to it.
    """

    __slots__ = (
        "bound",
        "digest",
        "directory",
        "executors",
        "handed",
        "included",
        "includes",
        "local",
        "module",
        "module_name",
        "parameters",
        "path",
        "pools",
        "presets",
        "settings",
        "source",
        "tasks",
    )

    def __init__(
        self,
        path: str,
        module: ModuleType,
        digest: str,
        source: bytes,
        tasks: dict[str, TaskDecl],
        parameters: dict[str, ParameterDecl] | None = None,
        bound_names: dict[str, TaskDecl] | None = None,
        pools: dict[str, int] | None = None,
        settings: dict[str, object] | None = None,
        presets: dict[str, dict[str, object]] | None = None,
        local: dict[str, object] | None = None,
        includes: dict[str, Include] | None = None,
        handed: dict[str, TaskDecl] | None = None,
        included: tuple[Include, ...] = (),
        executors: dict[str, ExecutorDecl] | None = None,
    ) -> None:
        """Gather one Zestfile's module and what it declares.

        Args:
            path: The Zestfile's path.
            module: The executed module.
            digest: The digest of the Zestfile's source.
            source: The Zestfile's bytes.
            tasks: The tasks the Zestfile owns, by name, in definition order.
            parameters: The shared parameters, by name.
            bound_names: Every task or source it owns that is bound to a name, by that name.
            pools: The limit of each pool it declares, by name.
            settings: What it gave to `settings(...)`.
            presets: The values of each preset it declares, by the preset's name.
            local: The parameter defaults of the `zest.local.toml` next to it.
            includes: The Zestfiles it includes, by the name it binds each to.
            handed: The tasks of included Zestfiles that it binds to a name, by that name.
            included: Every `Include` it created, in order.
            executors: The executors it declares, by name.
        """
        self.executors: dict[str, ExecutorDecl] = executors or {}
        self.included = included
        self.settings: dict[str, object] = settings or {}
        self.presets: dict[str, dict[str, object]] = presets or {}
        self.local: dict[str, object] = local or {}
        self.includes: dict[str, Include] = includes or {}
        self.handed: dict[str, TaskDecl] = handed or {}
        self.bound: dict[str, TaskDecl] = bound_names or {}
        self.path = path
        self.directory = os.path.dirname(path)
        self.parameters: dict[str, ParameterDecl] = parameters or {}
        self.pools: dict[str, int] = pools or {}
        self.module = module
        self.module_name = module.__name__
        self.digest = digest
        self.source = source
        self.tasks = tasks

    def included_files(self) -> list[LoadedZestfile]:
        """List the Zestfiles this one includes, directly or not, each once.

        Returns:
            The included Zestfiles, nearest first.
        """
        found: dict[str, LoadedZestfile] = {}
        todo = [include.loaded for include in self.included]
        while todo:
            loaded = todo.pop(0)
            if loaded.path not in found:
                found[loaded.path] = loaded
                todo.extend(include.loaded for include in loaded.included)
        return list(found.values())


def collect(module: ModuleType) -> dict[str, TaskDecl]:
    """Find the tasks of a module.

    Args:
        module: A Zestfile's executed module.

    Returns:
        The public names bound to task objects the module owns, in definition order.
    """
    tasks = {}
    for name, value in list(vars(module).items()):
        if name.startswith("_"):
            continue
        if isinstance(value, TaskDecl) and value.owner == module.__name__ and name not in tasks:
            tasks[name] = value
    return tasks


def bound(module: ModuleType) -> dict[str, TaskDecl]:
    """Find the tasks and sources a module's Zestfile owns that are bound to a name at its top level.

    Names that start with `_` are included.

    Args:
        module: A Zestfile's executed module.

    Returns:
        The declarations by name.
    """
    found: dict[str, TaskDecl] = {}
    for name, value in list(vars(module).items()):
        if isinstance(value, TaskDecl) and value.owner == module.__name__ and not name.startswith("__"):
            found.setdefault(name, value)
    return found


def output_locations(module: ModuleType | None, output_dir: str) -> tuple[str, ...]:
    """Find the directories that `**` in a static source doesn't enter, for the source of a Zestfile.

    These are, for the Zestfile and each Zestfile it includes, directly or not, the output directory next to it
    (the `output-dir` setting) and the directory of each `Out` template of the tasks it binds to a name, as
    `globbing.output_locations` gives them. They come from the Zestfiles' declarations and the `output-dir` setting
    alone, so they are the same wherever the source is evaluated.

    Args:
        module: The Zestfile's module; None for a source that no Zestfile owns, which skips the output directory
            at the project root and the ones that are skipped by name.
        output_dir: The `output-dir` setting, as `Settings.output_dir` gives it.

    Returns:
        The directories, as absolute paths.
    """
    if module is None:
        # A directory named `zest-out` is skipped by name already.
        if output_dir == DEFAULT_OUTPUT_DIR:
            return ()
        # A source that no Zestfile owns runs in the project root.
        root = importhook.installed_root()
        return (locations.output_root(root, root, output_dir),)
    root = importhook.installed_root()
    found: list[str] = []
    todo = [module]
    seen = set()
    while todo:
        current = todo.pop(0)
        if current.__name__ in seen:
            continue
        seen.add(current.__name__)
        found.extend(_own_locations(current, root, output_dir))
        todo.extend(include.loaded.module for include in vars(current).get(INCLUDED, ()))
    return tuple(dict.fromkeys(found))


def _own_locations(module: ModuleType, root: str, output_dir: str) -> tuple[str, ...]:
    """Find the output directory and the `Out` template directories of one Zestfile.

    Args:
        module: The Zestfile's module.
        root: The project root.
        output_dir: The `output-dir` setting.

    Returns:
        The directories, as absolute paths.
    """
    templates = set()
    for task in bound(module).values():
        try:
            infos = types.classify(task.fn)
        except Exception:  # noqa: BLE001, S112 -- lowering reports a task whose signature is wrong
            continue
        templates.update(i.template for i in infos if i.role == ir.Role.OUT and i.template is not None)
    # An executed Zestfile module always has `__file__` (set by `importhook.Loader`).
    directory = os.path.dirname(module.__file__)  # ty: ignore[no-matching-overload]
    return globbing.output_locations(directory, sorted(templates), locations.output_root(directory, root, output_dir))


def owner_locations(owner: str | None, output_dir: str) -> tuple[str, ...]:
    """Find the directories that `**` in a static source doesn't enter, given the module that owns the source.

    The invoker and the workers both use it, so they skip the same directories (see `output_locations`).

    Args:
        owner: The name of the Zestfile module that owns the source; None for a source no Zestfile owns.
        output_dir: The `output-dir` setting, as `Settings.output_dir` gives it.

    Returns:
        The directories, as absolute paths.

    Raises:
        RuntimeError: `owner` names a module that isn't loaded.
    """
    if owner is None:
        return output_locations(None, output_dir)
    module = sys.modules.get(owner)
    if module is None:
        raise RuntimeError(f"internal error: the Zestfile module `{owner}` that owns a source isn't loaded")
    return output_locations(module, output_dir)


def find(loaded: LoadedZestfile, name: str) -> TaskDecl | None:
    """Find the task or source that a locator's name stands for in a loaded Zestfile.

    A name starts with the root. That is a name the Zestfile binds at its top level (`synth`), or `module:name` for
    an object an imported module binds at its top level.

    Components follow, each after a `.`, that go along links to a task or source that has no name. They are
    `needs[N]` for the N-th decorator `needs` of a task, or the name of a parameter whose default is `needs(...)` or
    `each(...)`. Then comes the label of a `choose` branch, or the name of a parameter that the link sweeps with
    `each`. So `regress.runs.seed` is what `seed=each(...)` gives the link `runs=needs(...)` of `regress`.

    Args:
        loaded: The Zestfile the locator belongs to.
        name: The locator's name.

    Returns:
        The declaration; None when nothing the name describes exists.
    """
    if ":" in name:
        module_name, _, rest = name.partition(":")
        attribute, _, links = rest.partition(".")
        module = sys.modules.get(module_name)
        if module is None:
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                return None
        found = getattr(module, attribute, None)
    else:
        head, _, links = name.partition(".")
        found = loaded.bound.get(head)
    for part in links.split(".") if links else ():
        if found is None:
            return None
        found = _follow(found, part)
    if isinstance(found, Needs):
        found = None if isinstance(found.target, ChooseDecl) else found.target
    return found if isinstance(found, TaskDecl) else None


def _follow(found: object, part: str) -> object:
    """Follow one component of a locator's name from a task or from a `needs(...)`.

    Args:
        found: The task or `needs` link reached so far.
        part: The next component of the name.

    Returns:
        The object the component leads to; None when there is none.
    """
    if isinstance(found, TaskDecl):
        index = re.fullmatch(r"needs\[(\d+)\]", part)
        if index is not None:
            return found.links[int(index[1])] if int(index[1]) < len(found.links) else None

        for parameter in types.read_parameters(found.fn):
            if parameter.name == part:
                default = parameter.default
                return default.arg if isinstance(default, EachDecl) else default
        return None
    if isinstance(found, Needs):
        if isinstance(found.target, ChooseDecl) and part in found.target.branches:
            return found.target.branches[part]
        swept = found.fixed.get(part)
        return swept.arg if isinstance(swept, EachDecl) else None
    return None


def collect_parameters(module: ModuleType) -> dict[str, ParameterDecl]:
    """Find the `@parameter` definitions of a module.

    Args:
        module: A Zestfile's executed module.

    Returns:
        The definitions the module owns, by the name of their function.
    """
    found = {}
    for value in list(vars(module).values()):
        if isinstance(value, ParameterDecl) and value.owner == module.__name__ and value.name not in found:
            found[value.name] = value
    return found


def load(root: str, zestfile: str) -> LoadedZestfile:
    """Execute the Zestfile at a path for a project.

    The Zestfiles it includes are executed too, when it calls `include`.

    Args:
        root: The project root.
        zestfile: The Zestfile's path.

    Returns:
        The loaded Zestfile.

    Raises:
        UsageError: The Zestfile can't be loaded.
    """
    importhook.install(root)
    zestfile = os.path.abspath(zestfile)
    found = importhook.register(zestfile)
    return _execute(zestfile, found)


def pin_snapshot(root: str, zestfile: str, digest: str, source: bytes) -> ZestfileSource:
    """Make the recorded source of a Zestfile the one every Zestfile that includes it runs.

    A worker pins the snapshots of all the Zestfiles of a work item before it executes any of them, so that a
    Zestfile's `include` runs the recorded source of what it includes instead of what is on disk now (J5).

    Args:
        root: The project root.
        zestfile: The Zestfile's path.
        digest: The digest the recorded source must have.
        source: The recorded source.

    Returns:
        The registered source.

    Raises:
        UsageError: The source doesn't match the digest.
    """
    importhook.install(root)
    path = os.path.abspath(zestfile)
    found = importhook.register(path, source)
    if found.digest != digest:
        raise UsageError(f"the recorded source of {zestfile} doesn't match its digest")
    _Pinned.paths.add(path)
    return found


def load_snapshot(root: str, zestfile: str, digest: str, source: bytes) -> LoadedZestfile:
    """Execute the recorded source of a Zestfile instead of what is on disk now (J5).

    Args:
        root: The project root.
        zestfile: The Zestfile's path.
        digest: The digest the recorded source must have.
        source: The recorded source.

    Returns:
        The loaded Zestfile.

    Raises:
        UsageError: The source doesn't match the digest, or the Zestfile can't be loaded.
    """
    found = pin_snapshot(root, zestfile, digest, source)
    return _execute(os.path.abspath(zestfile), found)


def include(path: str) -> Include:
    """Include another Zestfile, so that its tasks can be run and depended on from this one.

    The path is relative to the Zestfile that calls `include`, and names a directory with a `Zestfile.py`
    in it, which can be anywhere, including `../shared`. The included Zestfile runs in its own directory and uses
    its own `@parameter` definitions. Call it at the top level of a Zestfile.

    Bind the result to a name to run its tasks as `name.task`. Take an attribute of it for one task, which can be
    bound to a name of its own or depended on with `needs`.

    Args:
        path: The directory of the Zestfile to include, or the Zestfile itself.

    Returns:
        The included Zestfile.

    Raises:
        UsageError: It is called outside the top level of a Zestfile, the Zestfile doesn't exist, the included
            Zestfile includes this one, or the included Zestfile can't be loaded.

    Examples:
        ```python
        cmodel = include("cmodel")          # zest cmodel.build
        build = include("cmodel").build     # zest build
        cbuild = include("cmodel").build    # zest cbuild
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#using-tasks-from-other-zestfiles.
    """
    owner = ownership.current_owner()
    if owner is None:
        raise UsageError("`include(...)` has to be called at the top level of a Zestfile")
    here = sys.modules[owner]
    zestfile = locate.zestfile_at(path, os.path.dirname(here.__file__))  # ty: ignore[no-matching-overload]
    if zestfile in _Executing.stack:
        cycle = " -> ".join([*_Executing.stack[_Executing.stack.index(zestfile) :], zestfile])
        raise UsageError(f"Zestfiles include each other: {cycle}\nremove one of the `include` calls")
    found = importhook.registered(zestfile) if zestfile in _Pinned.paths else importhook.register(zestfile)
    included = Include(path, _execute(zestfile, found))
    vars(here).setdefault(INCLUDED, []).append(included)
    return included


def declared_settings(root: str) -> dict[str, object]:
    """Read what the Zestfile at the project root gave to `settings(...)`.

    The Zestfile's top level is executed for its declarations only; its tasks aren't loaded (J11). A Zestfile
    that is loaded already isn't executed again.

    Args:
        root: The project root.

    Returns:
        What it gave to `settings(...)`; empty when the root has no Zestfile or it doesn't call `settings`.

    Raises:
        UsageError: The Zestfile can't be loaded.
    """
    module = _root_module(root)
    return {} if module is None else dict(vars(module).get(SETTINGS, {}))


def declared_executors(root: str) -> dict[str, ExecutorDecl]:
    """Read the executors the Zestfile at the project root declares.

    The Zestfile's top level is executed for its declarations only, as for `declared_settings` (J11).

    Args:
        root: The project root.

    Returns:
        The executors by name; empty when the root has no Zestfile or it declares none.

    Raises:
        UsageError: The Zestfile can't be loaded.
    """
    module = _root_module(root)
    return {} if module is None else dict(vars(module).get(EXECUTORS, {}))


def _root_module(root: str) -> ModuleType | None:
    """Find the executed module of the Zestfile at the project root, executing it when it isn't loaded.

    Args:
        root: The project root.

    Returns:
        The module; None when the root has no Zestfile.

    Raises:
        UsageError: The Zestfile can't be loaded.
    """
    zestfile = os.path.join(root, locate.ZESTFILE)
    if not os.path.isfile(zestfile):
        return None
    importhook.install(root)
    name = importhook.module_name(root, zestfile)
    module = sys.modules.get(name) if importhook.is_executed(name) else None
    if module is None:
        module = load(root, zestfile).module
    return module


def read_local(directory: str) -> dict[str, object]:
    """Read the parameter defaults of the `zest.local.toml` in a directory.

    Args:
        directory: The directory of a Zestfile.

    Returns:
        The file's top-level values, without its `[tool.zest]` table of settings; empty when the file doesn't exist.

    Raises:
        UsageError: The file isn't valid TOML.
    """
    path = os.path.join(directory, LOCAL_TOML)
    try:
        with open(path, "rb") as f:
            found = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise UsageError(f"can't read {path}: {e}") from e
    found.pop("tool", None)
    return found


def _execute(zestfile: str, found: ZestfileSource) -> LoadedZestfile:
    """Import a registered Zestfile and collect what it declares.

    Args:
        zestfile: The Zestfile's absolute path.
        found: The source registered for the Zestfile.

    Returns:
        The loaded Zestfile.

    Raises:
        UsageError: Importing the Zestfile raised an exception.
    """
    _Executing.stack.append(zestfile)
    try:
        module = importhook.import_zestfile(zestfile)
    except UsageError:
        raise
    except Exception as e:
        raise UsageError(_load_failure(zestfile, e)) from e
    finally:
        _Executing.stack.pop()
    includes = {name: v for name, v in vars(module).items() if isinstance(v, Include) and not name.startswith("_")}
    given = {id(task) for include in vars(module).get(INCLUDED, ()) for task in include.given.values()}
    handed = {
        name: v
        for name, v in vars(module).items()
        if isinstance(v, TaskDecl) and id(v) in given and v.owner != module.__name__ and not name.startswith("_")
    }
    return LoadedZestfile(
        zestfile,
        module,
        found.digest,
        found.source,
        collect(module),
        collect_parameters(module),
        bound(module),
        dict(vars(module).get(POOLS, {})),
        dict(vars(module).get(SETTINGS, {})),
        dict(vars(module).get(PRESETS, {})),
        read_local(os.path.dirname(zestfile)),
        includes,
        handed,
        tuple(vars(module).get(INCLUDED, ())),
        dict(vars(module).get(EXECUTORS, {})),
    )


def _load_failure(zestfile: str, error: Exception) -> str:
    # traceback takes about 16 ms to import, and only a Zestfile that fails to load needs it.
    """Word the error for a Zestfile that raised an exception when it was imported.

    Args:
        zestfile: The Zestfile's path.
        error: The exception.

    Returns:
        The message, with the traceback from the Zestfile's own frames.
    """
    import traceback

    tb = error.__traceback__
    # skip the frames of the import machinery, which come before the Zestfile's own
    while tb is not None and tb.tb_frame.f_code.co_filename != zestfile:
        tb = tb.tb_next
    text = "".join(traceback.format_exception(type(error), error, tb)).rstrip()
    return f"couldn't load {zestfile}\n{text}"
