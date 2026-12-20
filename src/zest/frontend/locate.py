"""Finding the Zestfile and the project root (wiki Architecture §2)."""

import os

from zest.core.errors import UsageError

ZESTFILE = "Zestfile.py"


def nearest_zestfile(start: str) -> str | None:
    """Find the nearest `Zestfile.py` at or above a directory.

    Args:
        start: The directory to start from.

    Returns:
        The path of the file; None when no directory up to the root has one.
    """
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
    """Find the Zestfile that `path:task` names: `path/Zestfile.py`, or the file itself, relative to `cwd`.

    Args:
        path: The text before the colon.
        cwd: The directory that `path` is relative to.

    Returns:
        The Zestfile's path.

    Raises:
        UsageError: The Zestfile doesn't exist.
    """
    full = os.path.normpath(os.path.join(cwd, path))
    if os.path.isdir(full):
        full = os.path.join(full, ZESTFILE)
    if not os.path.isfile(full):
        raise UsageError(f"no Zestfile at `{path}`: {full} doesn't exist")
    return full


def project_root(zestfile: str) -> str:
    """Find the project root for a Zestfile.

    Args:
        zestfile: The Zestfile's path.

    Returns:
        The nearest directory above it with a `pyproject.toml`, else the nearest with `.git`, else the Zestfile's own
        directory.
    """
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
