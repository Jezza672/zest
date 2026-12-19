"""Putting a location in the state a run needs (wiki Architecture §6, J32, J36).

Emptying `out` moves what Zest didn't write to `.zest/rescued/`; it deletes only files the manifest shows Zest
wrote and that are unchanged. Restoring an entry writes its files into a location emptied the same way, so
what Zest has no record of is moved aside rather than destroyed. Large files are cloned from the entry, never
hard linked.
"""

import os
import shutil
import stat
import uuid
from typing import NamedTuple

from zest.platform import adapter
from zest.state import entries, manifests
from zest.state.fileindex import FileIndex
from zest.state.hashing import stat_key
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


def rescue_warning(task: str, location: str, moved: list[Rescued]) -> str:
    """The warning for files that emptying `location` moved out of the way."""
    shown = ", ".join(f"`{os.path.relpath(m.original, location)}`" for m in moved[:3])
    if len(moved) > 3:
        shown += f" and {len(moved) - 3} more"
    destination = os.path.dirname(moved[0].moved_to) if len(moved) == 1 else _common(moved)
    return (
        f"`{task}` emptied `{location}`, which held {len(moved)} file{'s' if len(moved) != 1 else ''} that Zest "
        f"didn't write ({shown}). They were moved to `{destination}` and are deleted after a week"
    )


def _common(moved: list[Rescued]) -> str:
    return os.path.commonpath([os.path.dirname(m.moved_to) for m in moved])


def restore(
    layout: Layout,
    entry: entries.Entry,
    run: str,
    entry_name: str,
    values: dict[str, tuple[tuple[str, str, str], ...]],
    index: FileIndex | None = None,
) -> list[Rescued]:
    """Put the outputs of `entry` in place, location by location, and write each location's manifest.

    A location's manifest says it is being written until the files are in place. A file or link that is in
    the way and that the old manifest doesn't account for is moved to `.zest/rescued/`; the moved files are
    returned. `values` are the (name, tag, text) triples behind each location's hash, by location. When
    `index` is given, it learns the digests of the files that were written, with their new stats.

    Raises:
        entries.EntryGone: the entry was removed or replaced by another invocation while it was being restored.
        OSError: a file can't be written.
    """
    moved: list[Rescued] = []
    for location, files in entry.outputs:
        old = manifests.read(layout, location)
        behind = values.get(location, ())
        manifests.begin(layout, location, run, behind)
        by_rel = {f.rel: f for f in files}
        root = by_rel.get("")
        if root is not None and root.kind == entries.FILE:
            moved.extend(_clear_file(layout, location, old))
        else:
            moved.extend(empty(layout, location, old))
        try:
            _write(entry, location, files, index)
            if any(f.large is not None for f in files) and not entries.unchanged(entry):
                raise entries.EntryGone(entry.path)
        except FileNotFoundError as e:
            if not os.path.exists(entry.path):
                raise entries.EntryGone(entry.path) from e
            raise
        manifests.finish(layout, location, run, behind, entry=entry_name)
    return moved


def _clear_file(layout: Layout, location: str, old: manifests.Manifest | None) -> list[Rescued]:
    """Make room for a file at `location`: delete what Zest wrote and left alone, move anything else."""
    try:
        info = os.lstat(location)
    except FileNotFoundError:
        os.makedirs(os.path.dirname(location), exist_ok=True)
        return []
    if not stat.S_ISDIR(info.st_mode) and manifests.accounts_for(old, "", manifests.stat_of(location, info)):
        os.unlink(location)
        return []
    rescue = os.path.join(layout.sub("rescued"), uuid.uuid4().hex[:12], os.path.basename(location))
    return [_rescue(location, rescue)]


def _write(entry: entries.Entry, location: str, files: tuple[entries.StoredFile, ...], index: FileIndex | None) -> None:
    dirs: list[tuple[str, int]] = []
    for f in files:
        path = location if not f.rel else os.path.join(location, f.rel)
        if f.kind == entries.DIR:
            os.makedirs(path, exist_ok=True)
            dirs.append((path, f.mode))
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if f.kind == entries.LINK:
            os.symlink(f.target, path)
            continue
        if f.large is not None:
            adapter.clone_file(entries.large_path(entry, f.large), path)
        else:
            assert f.inline is not None, "a file is stored inline or apart"
            offset, length = f.inline
            with open(path, "wb") as out:
                out.write(entry.data[offset : offset + length])
        os.chmod(path, f.mode)
        if index is not None and f.digest is not None:
            index.record(path, stat_key(os.stat(path)), f.digest, f.fingerprint)
    for path, mode in reversed(dirs):
        os.chmod(path, mode)
