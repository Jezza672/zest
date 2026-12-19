"""Finding the Zestfile and the project root (wiki Architecture §2)."""

import os

from zest.core.errors import UsageError

ZESTFILE = "Zestfile.py"


def nearest_zestfile(start: str) -> str | None:
    """The nearest `Zestfile.py` at or above `start`."""
    directory = os.path.abspath(start)
    while True:
        candidate = os.path.join(directory, ZESTFILE)
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def zestfile_at(path: str, cwd: str) -> str:
    """The Zestfile that `path:task` names: `path/Zestfile.py`, or the file itself, relative to `cwd`."""
    full = os.path.normpath(os.path.join(cwd, path))
    if os.path.isdir(full):
        full = os.path.join(full, ZESTFILE)
    if not os.path.isfile(full):
        raise UsageError(f"no Zestfile at `{path}`: {full} doesn't exist")
    return full


def project_root(zestfile: str) -> str:
    """The nearest directory with a `pyproject.toml`, else the one holding `.git`, else the Zestfile's own."""
    start = os.path.dirname(os.path.abspath(zestfile))
    for marker in ("pyproject.toml", ".git"):
        directory = start
        while True:
            if os.path.exists(os.path.join(directory, marker)):
                return directory
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
    return start
