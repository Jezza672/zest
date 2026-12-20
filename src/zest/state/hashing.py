"""sha256 of files and trees, and the stat records that tell whether a file changed (wiki Architecture §5, §6).

A file is read in chunks large enough to release the GIL. A directory is hashed as the sorted list of every
file below it, with each file's relative name and content digest: names that start with `.` are included, a
link to a directory is followed without going round a loop, and the paths in `skip` are left out.
"""

import hashlib
import os
import stat
from collections.abc import Callable, Collection
from typing import NamedTuple

CHUNK = 1 << 20

StatKey = tuple[int, int, int, int, int]
"""A file's size, modification time (ns), change time (ns), inode and device."""


class TreeFile(NamedTuple):
    """A file below a directory that was walked."""

    rel: str
    """The path relative to the directory."""
    path: str
    """The absolute path."""
    stat: StatKey
    """The stat of the file the path names; a link is followed."""


def stat_key(info: os.stat_result) -> StatKey:
    """Pick the parts of a stat result that tell whether a file changed.

    Args:
        info: The result of `os.stat`.

    Returns:
        The size, modification time, change time, inode and device.
    """
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev)


def digest_file(path: str) -> bytes:
    """Hash a file's content, reading it in chunks.

    Args:
        path: The file.

    Returns:
        The SHA-256 digest.

    Raises:
        OSError: The file can't be read.
    """
    h = hashlib.sha256()
    buffer = bytearray(CHUNK)
    view = memoryview(buffer)
    with open(path, "rb", buffering=0) as f:
        while True:
            n = f.readinto(buffer)
            if not n:
                break
            h.update(view[:n])
    return h.digest()


def digest_bytes(data: bytes) -> bytes:
    """Hash some bytes.

    Args:
        data: The bytes.

    Returns:
        The SHA-256 digest.
    """
    return hashlib.sha256(data).digest()


def frame(*parts: bytes) -> bytes:
    """Join byte strings so that no two different lists of parts give the same bytes.

    Args:
        *parts: The byte strings, each prefixed with its length in the result.

    Returns:
        The joined bytes.
    """
    return b"".join(len(p).to_bytes(8, "big") + p for p in parts)


def walk_tree(root: str, skip: Collection[str] = ()) -> list[TreeFile]:
    """List every file below a directory, sorted by relative name.

    A link to a file counts as that file. A link to a directory is entered, unless the directory is one that the
    walk is already inside, which would go round a loop. A link that leads nowhere is left out. `skip` holds
    absolute paths that are left out with everything below, matched by name and by the file or directory they are,
    so a path reached through a link is left out as well.

    Args:
        root: The directory.
        skip: Absolute paths to leave out, with everything below.

    Returns:
        The files, sorted by relative name.

    Raises:
        OSError: `root` can't be read.
    """
    found: list[TreeFile] = []
    top = os.stat(root)
    names = set(skip)
    identities = set()
    for path in skip:
        try:
            info = os.stat(path)
        except OSError:
            continue
        identities.add((info.st_dev, info.st_ino))
    _walk(root, "", {(top.st_dev, top.st_ino)}, (names, identities), found)
    found.sort(key=lambda f: f.rel)
    return found


def _walk(
    directory: str,
    rel: str,
    ancestors: set[tuple[int, int]],
    skip: tuple[set[str], set[tuple[int, int]]],
    found: list[TreeFile],
) -> None:
    """Add the files below a directory to a list, depth first.

    Args:
        directory: The directory to read; one that can't be read is skipped.
        rel: The directory's path relative to the root of the walk; empty for the root.
        ancestors: The (device, inode) of each directory the walk is inside, to avoid loops through links.
        skip: The paths and the (device, inode) identities to leave out.
        found: Where files are added.
    """
    try:
        with os.scandir(directory) as scanned:
            entries = list(scanned)
    except OSError:
        return
    for entry in entries:
        path = entry.path
        if path in skip[0]:
            continue
        child = f"{rel}/{entry.name}" if rel else entry.name
        try:
            info = entry.stat()  # follows a link
        except OSError:
            continue
        if (info.st_dev, info.st_ino) in skip[1]:
            continue
        if stat.S_ISDIR(info.st_mode):
            ident = (info.st_dev, info.st_ino)
            if ident in ancestors:
                continue
            ancestors.add(ident)
            try:
                _walk(path, child, ancestors, skip, found)
            finally:
                ancestors.discard(ident)
        elif stat.S_ISREG(info.st_mode):
            found.append(TreeFile(child, path, stat_key(info)))


def tree_digest(files: list[TreeFile], digest_of: Callable[[TreeFile], bytes]) -> bytes:
    """Compute the digest of a listing: each file's relative name and content digest, in order of name.

    Args:
        files: The files, sorted by relative name.
        digest_of: Gives a file's content digest.

    Returns:
        The SHA-256 digest of the framed names and digests.
    """
    h = hashlib.sha256()
    for f in files:
        h.update(frame(f.rel.encode("utf-8", "surrogateescape"), digest_of(f)))
    return h.digest()
