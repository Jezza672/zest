"""The probe of atomic, non-replacing operations, run when `.zest/` is created (J27)."""

import errno
import os
import shutil
from types import ModuleType

from zest.state import atomic
from zest.state.errors import StateError


def probe(directory: str) -> None:
    """Check that a directory's filesystem supports the atomic operations the cache needs.

    The operations are exclusive create, a hard link onto an existing name, and a rename onto a non-empty
    directory. The files the probe makes are removed again.

    Args:
        directory: The directory to probe, where the probe makes a directory of its own.

    Raises:
        StateError: One of the operations doesn't behave, or fails; the message names the operation and the
            directory.
    """
    fs = atomic.fs
    base = os.path.join(directory, f"probe-{os.getpid()}")
    step = ["creating a directory"]
    try:
        fs.makedirs(base, exist_ok=True)
        try:
            _check(fs, base, directory, step)
        finally:
            _clean(fs, base)
    except OSError as e:
        raise StateError(
            f"can't probe the filesystem holding {directory}: {step[0]} failed: {e.strerror or e}\n"
            "check that the project directory is writable and on a local or standard network filesystem"
        ) from e


def _fail(operation: str, directory: str) -> StateError:
    """Make the error for an operation the filesystem doesn't support the way the cache needs.

    Args:
        operation: The operation, as a phrase.
        directory: The directory that was probed.

    Returns:
        The error, which tells the user to put the project on a local or standard network filesystem.
    """
    return StateError(
        f"the filesystem holding {directory} doesn't support {operation} the way the cache needs\n"
        "Zest keeps its cache in `.zest/` at the project root; put the project on a local or standard network filesystem"
    )


def _check(fs: ModuleType, base: str, directory: str, step: list[str]) -> None:
    """Run the probe's steps.

    Args:
        fs: The module the operations go through.
        base: The directory the probe works in.
        directory: The directory being probed, for messages.
        step: A one-item list that holds the operation in progress, for the message of an `OSError`.

    Raises:
        StateError: An operation doesn't behave.
    """
    step[0] = "an exclusive create"
    first = os.path.join(base, "a")
    fd = fs.open(first, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    fs.close(fd)
    try:
        fd = fs.open(first, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        pass
    else:
        fs.close(fd)
        raise _fail("an exclusive create", directory)

    step[0] = "a hard link"
    second = os.path.join(base, "b")
    fd = fs.open(second, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    fs.close(fd)
    try:
        fs.link(first, second)
    except FileExistsError:
        pass
    else:
        raise _fail("a hard link onto an existing name", directory)

    step[0] = "a rename onto a non-empty directory"
    src, dst = os.path.join(base, "d1"), os.path.join(base, "d2")
    fs.mkdir(src)
    fs.mkdir(dst)
    fd = fs.open(os.path.join(dst, "x"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    fs.close(fd)
    try:
        fs.rename(src, dst)
    except OSError as e:
        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise _fail("a rename onto a non-empty directory", directory) from e
    else:
        raise _fail("a rename onto a non-empty directory", directory)


def _clean(fs: ModuleType, base: str) -> None:
    """Remove the probe's directory.

    Args:
        fs: The module the operations go through.
        base: The probe's directory.
    """
    shutil.rmtree(base, ignore_errors=True)
