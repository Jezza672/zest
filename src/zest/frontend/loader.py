"""Executing Zestfiles and collecting what they declare (wiki Architecture §2)."""

import importlib
import os
import re
import sys
from types import ModuleType

from zest.core import ir
from zest.core.errors import UsageError
from zest.frontend import globbing, importhook, types
from zest.frontend.declarations import ChooseDecl, EachDecl, Needs, ParameterDecl, TaskDecl
from zest.frontend.importhook import ZestfileSource


class LoadedZestfile:
    """One executed Zestfile: its module, its digest, the tasks it owns in definition order and its shared parameters by name.

    `bound` holds every task or source it owns that is bound to a name at its top level, names that start with
    `_` included.
    """

    __slots__ = ("bound", "digest", "directory", "module", "module_name", "parameters", "path", "source", "tasks")

    def __init__(
        self,
        path: str,
        module: ModuleType,
        digest: str,
        source: bytes,
        tasks: dict[str, TaskDecl],
        parameters: dict[str, ParameterDecl] | None = None,
        bound_names: dict[str, TaskDecl] | None = None,
    ) -> None:
        """Gathers one Zestfile's module and what it declares.

        Args:
            path: The Zestfile's path.
            module: The executed module.
            digest: The digest of the Zestfile's source.
            source: The Zestfile's bytes.
            tasks: The tasks the Zestfile owns, by name, in definition order.
            parameters: The shared parameters, by name.
            bound_names: Every task or source it owns that is bound to a name, by that name.
        """
        self.bound: dict[str, TaskDecl] = bound_names or {}
        self.path = path
        self.directory = os.path.dirname(path)
        self.parameters: dict[str, ParameterDecl] = parameters or {}
        self.module = module
        self.module_name = module.__name__
        self.digest = digest
        self.source = source
        self.tasks = tasks


def collect(module: ModuleType) -> dict[str, TaskDecl]:
    """The tasks of a module: public names bound to task objects it owns."""
    tasks = {}
    for name, value in list(vars(module).items()):
        if name.startswith("_"):
            continue
        if isinstance(value, TaskDecl) and value.owner == module.__name__ and name not in tasks:
            tasks[name] = value
    return tasks


def bound(module: ModuleType) -> dict[str, TaskDecl]:
    """Finds the tasks and sources a module's Zestfile owns that are bound to a name at its top level.

    Names that start with `_` are included.
    """
    found: dict[str, TaskDecl] = {}
    for name, value in list(vars(module).items()):
        if isinstance(value, TaskDecl) and value.owner == module.__name__ and not name.startswith("__"):
            found.setdefault(name, value)
    return found


def output_locations(module: ModuleType | None) -> tuple[str, ...]:
    """The directories `**` in a static source doesn't enter, as `globbing.output_locations` gives them, for the source of the Zestfile `module`: the output directory next to it and the directory of each `Out` template of the tasks it owns.

    They come from the Zestfile's declarations alone, so they are the same wherever the source is evaluated. A
    source that no Zestfile owns (`module` is None) has none beyond the directories that are skipped by name.
    """
    if module is None:
        return ()
    templates = set()
    for task in bound(module).values():
        try:
            infos = types.classify(task.fn)
        except Exception:  # noqa: BLE001, S112 -- lowering reports a task whose signature is wrong
            continue
        templates.update(i.template for i in infos if i.role == ir.Role.OUT and i.template is not None)
    # An executed Zestfile module always has `__file__` (set by `importhook.Loader`).
    return globbing.output_locations(os.path.dirname(module.__file__), sorted(templates))  # ty: ignore[no-matching-overload]


def owner_locations(owner: str | None) -> tuple[str, ...]:
    """`output_locations` for the Zestfile module named `owner`, which is None for a source no Zestfile owns.

    Used by the invoker and by workers, so both skip the same directories.

    Raises:
        RuntimeError: `owner` names a module that isn't loaded.
    """
    if owner is None:
        return output_locations(None)
    module = sys.modules.get(owner)
    if module is None:
        raise RuntimeError(f"internal error: the Zestfile module `{owner}` that owns a source isn't loaded")
    return output_locations(module)


def find(loaded: LoadedZestfile, name: str) -> TaskDecl | None:
    """The task or source a locator's name stands for in a loaded Zestfile, or None.

    A name starts with the root: a name the Zestfile binds at its top level (`synth`), or `module:name` for an
    object an imported module binds at its top level. Components follow, each after a `.`, that go along
    links to a task or source that has no name: `needs[N]` for the N-th decorator `needs` of a task, the name
    of a parameter whose default is `needs(...)` or `each(...)`, then the label of a `choose` branch or the
    name of a parameter that the link sweeps with `each`. So `regress.runs.seed` is what `seed=each(...)`
    gives the link `runs=needs(...)` of `regress`.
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
    """The object a link `part` leads to from a task or from a `needs(...)`."""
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
    """The `@parameter` definitions a module owns, by the name of their function."""
    found = {}
    for value in list(vars(module).values()):
        if isinstance(value, ParameterDecl) and value.owner == module.__name__ and value.name not in found:
            found[value.name] = value
    return found


def load(root: str, zestfile: str) -> LoadedZestfile:
    """Execute the Zestfile at `zestfile` for the project at `root`."""
    importhook.install(root)
    zestfile = os.path.abspath(zestfile)
    found = importhook.register(zestfile)
    return _execute(root, zestfile, found)


def load_snapshot(root: str, zestfile: str, digest: str, source: bytes) -> LoadedZestfile:
    """Execute the recorded source of a Zestfile instead of what is on disk now (J5)."""
    importhook.install(root)
    found = importhook.register(os.path.abspath(zestfile), source)
    if found.digest != digest:
        raise UsageError(f"the recorded source of {zestfile} doesn't match its digest")
    return _execute(root, os.path.abspath(zestfile), found)


def _execute(root: str, zestfile: str, found: ZestfileSource) -> LoadedZestfile:
    try:
        module = importhook.import_zestfile(zestfile)
    except UsageError:
        raise
    except Exception as e:
        raise UsageError(_load_failure(zestfile, e)) from e
    return LoadedZestfile(
        zestfile, module, found.digest, found.source, collect(module), collect_parameters(module), bound(module)
    )


def _load_failure(zestfile: str, error: Exception) -> str:
    # traceback takes about 16 ms to import, and only a Zestfile that fails to load needs it.
    import traceback

    tb = error.__traceback__
    # skip the frames of the import machinery, which come before the Zestfile's own
    while tb is not None and tb.tb_frame.f_code.co_filename != zestfile:
        tb = tb.tb_next
    text = "".join(traceback.format_exception(type(error), error, tb)).rstrip()
    return f"couldn't load {zestfile}\n{text}"
