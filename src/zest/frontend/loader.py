"""Executing Zestfiles and collecting what they declare (architecture.md §2)."""

import os

from zest.core.errors import UsageError
from zest.frontend import importhook, ownership
from zest.frontend.declarations import TaskDecl


class LoadedZestfile:
    """One executed Zestfile: its module, its digest and the tasks it owns, in definition order."""

    __slots__ = ("digest", "module", "module_name", "path", "source", "tasks")

    def __init__(self, path, module, digest, source, tasks):
        self.path = path
        self.module = module
        self.module_name = module.__name__
        self.digest = digest
        self.source = source
        self.tasks = tasks


def collect(module) -> dict[str, TaskDecl]:
    """The tasks of a module: public names bound to task objects it owns."""
    tasks = {}
    for name, value in list(vars(module).items()):
        if name.startswith("_"):
            continue
        if isinstance(value, TaskDecl) and value.owner == module.__name__ and name not in tasks:
            tasks[name] = value
    return tasks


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


def _execute(root: str, zestfile: str, found) -> LoadedZestfile:
    ownership.reset(importhook.module_name(root, zestfile))
    try:
        module = importhook.import_zestfile(zestfile)
    except UsageError:
        raise
    except Exception as e:
        raise UsageError(_load_failure(zestfile, e)) from e
    return LoadedZestfile(zestfile, module, found.digest, found.source, collect(module))


def _load_failure(zestfile: str, error: Exception) -> str:
    import traceback

    tb = error.__traceback__
    # skip the frames of the import machinery, which come before the Zestfile's own
    while tb is not None and tb.tb_frame.f_code.co_filename != zestfile:
        tb = tb.tb_next
    text = "".join(traceback.format_exception(type(error), error, tb)).rstrip()
    return f"couldn't load {zestfile}\n{text}"
