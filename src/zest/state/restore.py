"""Putting a location in the state a run needs (architecture.md §6, J36). Emptying `out` moves what Zest didn't
write to `.zest/rescued/`; it deletes only files the manifest shows Zest wrote and that are unchanged."""

import os
import shutil
import stat
import uuid
from typing import NamedTuple

from zest.state import manifests
from zest.state.layout import Layout


class Rescued(NamedTuple):
    """A file or link that emptying moved: where it was and where it is now."""

    original: str
    moved_to: str


def empty(layout: Layout, location: str, manifest: manifests.Manifest | None) -> list[Rescued]:
    """Empty the directory `location`, creating it when it doesn't exist.

    What `manifest` shows Zest wrote, unchanged, is deleted. Any other file or link is moved to a new
    directory under `.zest/rescued/`, keeping its path below `location`. Directories are removed once they
    are empty. A `location` that is a file or a link is moved aside the same way, and replaced by a directory.
    Returns what was moved.
    """
    moved: list[Rescued] = []
    rescue = os.path.join(layout.sub("rescued"), f"{uuid.uuid4().hex[:12]}")
    try:
        top = os.lstat(location)
    except FileNotFoundError:
        os.makedirs(location, exist_ok=True)
        return moved
    if not stat.S_ISDIR(top.st_mode):
        moved.append(_rescue(location, os.path.join(rescue, os.path.basename(location))))
        os.makedirs(location, exist_ok=True)
        return moved
    _empty(location, "", manifest, rescue, moved)
    return moved


def _empty(directory: str, rel: str, manifest: manifests.Manifest | None, rescue: str, moved: list[Rescued]) -> None:
    with os.scandir(directory) as scanned:
        entries = sorted(scanned, key=lambda e: e.name)
    for entry in entries:
        child = f"{rel}/{entry.name}" if rel else entry.name
        info = entry.stat(follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            _empty(entry.path, child, manifest, rescue, moved)
            try:
                os.rmdir(entry.path)
            except OSError:
                pass
            continue
        now = manifests.stat_of(entry.path, info)
        if manifests.accounts_for(manifest, child, now):
            os.unlink(entry.path)
        else:
            moved.append(_rescue(entry.path, os.path.join(rescue, child)))


def _rescue(path: str, to: str) -> Rescued:
    os.makedirs(os.path.dirname(to), exist_ok=True)
    shutil.move(path, to)
    return Rescued(path, to)
