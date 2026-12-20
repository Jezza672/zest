"""Write-and-rename, exclusive create, publishing by link or directory rename, and moves to trash/.

Every function goes through `fs`, which is the `os` module unless a test replaces it with an object that
injects faults (stale stats, a retransmitted exclusive create, and so on).
"""

import errno
import itertools
import os
import socket
import uuid

fs = os

_counter = itertools.count()


_HOST = "".join(c if c.isalnum() else "_" for c in socket.gethostname())[:32]


def _tmp_name(path: str) -> str:
    """Make a temporary name unique to this host, process and call, so machines sharing a filesystem don't collide.

    Args:
        path: The path the temporary file is for; the name is that path with a suffix.

    Returns:
        `<path>.tmp-<host>-<pid>-<counter>-<random>`.
    """
    return f"{path}.tmp-{_HOST}-{os.getpid()}-{next(_counter)}-{uuid.uuid4().hex[:8]}"


def write_atomic(path: str, data: bytes) -> None:
    """Write data under a temporary name and move it into place, replacing whatever was there.

    Args:
        path: The file to write.
        data: Its new content.
    """
    tmp = _tmp_name(path)
    try:
        _write_new(tmp, data)
        fs.replace(tmp, path)
    except BaseException:
        _remove(tmp)
        raise


def create_exclusive(path: str, data: bytes) -> bool:
    """Create a file only if the name is free.

    Args:
        path: The file to create.
        data: Its content.

    Returns:
        Whether this call created it.
    """
    tmp = _tmp_name(path)
    try:
        _write_new(tmp, data)
        try:
            fs.link(tmp, path)
        except FileExistsError:
            return False
    finally:
        _remove(tmp)
    return True


def _write_new(path: str, data: bytes) -> None:
    """Create a file that must not exist and write all of the data to it. A plain write, which isn't atomic.

    Args:
        path: The file to create.
        data: Its content.
    """
    fd = fs.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        view = memoryview(data)
        while view:
            view = view[fs.write(fd, view) :]
    finally:
        fs.close(fd)


def publish_link(src: str, dst: str) -> bool:
    """Publish a file by a hard link that fails if the destination exists.

    Args:
        src: The file to publish.
        dst: The name to publish it under.

    Returns:
        Whether this call won.
    """
    try:
        fs.link(src, dst)
    except FileExistsError:
        return False
    return True


def publish_dir(src: str, dst: str) -> bool:
    """Publish a directory by a rename that fails if the destination is a non-empty directory.

    Args:
        src: The directory to publish.
        dst: The name to publish it under.

    Returns:
        Whether this call won.
    """
    try:
        fs.rename(src, dst)
    except OSError as e:
        if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return False
        raise
    return True


def move_to_trash(trash_dir: str, path: str) -> str:
    """Move a file or directory into `trash/` under a unique name, so it can be deleted later.

    Args:
        trash_dir: The `trash/` directory, created when it doesn't exist.
        path: What to move.

    Returns:
        The new path.
    """
    fs.makedirs(trash_dir, exist_ok=True)
    target = os.path.join(trash_dir, f"{os.path.basename(path)}-{os.getpid()}-{next(_counter)}")
    fs.rename(path, target)
    return target


def _remove(path: str) -> None:
    """Delete a file, ignoring one that is already gone.

    Args:
        path: The file.
    """
    try:
        fs.unlink(path)
    except FileNotFoundError:
        pass
