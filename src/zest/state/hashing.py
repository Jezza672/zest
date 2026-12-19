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
    """A file below a directory that was walked: its path relative to the directory, its absolute path and
    the `StatKey` of the file it names (a link is followed)."""

    rel: str
    path: str
    stat: StatKey


def stat_key(info: os.stat_result) -> StatKey:
    """The parts of a stat result that tell whether a file changed."""
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev)


def digest_file(path: str) -> bytes:
    """The sha256 digest of a file's content, read in chunks."""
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
    return hashlib.sha256(data).digest()


def frame(*parts: bytes) -> bytes:
    """`parts` joined so that no two different lists of parts give the same bytes."""
    return b"".join(len(p).to_bytes(8, "big") + p for p in parts)


def walk_tree(root: str, skip: Collection[str] = ()) -> list[TreeFile]:
    """Every file below the directory `root`, sorted by relative name.

    A link to a file counts as that file; a link to a directory is entered, unless the directory is one
    that the walk is already inside, which would go round a loop. A link that leads nowhere is left out.
    `skip` holds absolute paths that are left out with everything below, matched by name and by the file or
    directory they are, so a path reached through a link is left out as well.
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
    """The digest of a listing: each file's relative name and content digest, in order of name."""
    h = hashlib.sha256()
    for f in files:
        h.update(frame(f.rel.encode("utf-8", "surrogateescape"), digest_of(f)))
    return h.digest()
