"""Putting a location in the state a run needs (wiki Architecture §6, J32, J36).

Emptying `out` before a run moves what Zest didn't write to `.zest/rescued/`; it deletes only files the manifest
shows Zest wrote and that are unchanged. Restoring an entry replaces or removes a file only when the manifest
shows Zest wrote it and it is unchanged; any other file stops the restore, before anything is changed, unless
the restore is forced. Large files are cloned from the entry, never hard linked.
"""

import os
import shutil
import stat
import uuid
from collections.abc import Collection
from typing import NamedTuple

from zest.platform import adapter
from zest.state import entries, hashing, manifests
from zest.state.fileindex import FileIndex
from zest.state.hashing import stat_key
from zest.state.layout import Layout


class Rescued(NamedTuple):
    """A file or link that emptying moved: where it was and where it is now."""

    original: str
    moved_to: str


def empty(
    layout: Layout,
    location: str,
    manifest: manifests.Manifest | None,
    keep: Collection[str] = (),
    destroy: bool = False,
    verify: bool = False,
) -> list[Rescued]:
    """Empty the directory `location`, creating it when it doesn't exist.

    What `manifest` shows Zest wrote, unchanged, is deleted. Any other file or link is moved to a new
    directory under `.zest/rescued/`, keeping its path below `location`, or deleted when `destroy` is set.
    The paths in `keep`, relative to `location`, are left where they are. Directories are removed once they
    are empty. A `location` that is a file or a link is moved aside, or deleted, the same way, and replaced by
    a directory. Returns what was moved.

    With `verify` (and `destroy`), a file or link that `manifest` doesn't show Zest wrote, unchanged, isn't
    deleted: the call raises `RestoreBlocked` naming it, after deleting what came before it.
    """
    moved: list[Rescued] = []
    rescue = None if destroy else os.path.join(layout.sub("rescued"), f"{uuid.uuid4().hex[:12]}")
    try:
        top = os.lstat(location)
    except FileNotFoundError:
        os.makedirs(location, exist_ok=True)
        return moved
    if not stat.S_ISDIR(top.st_mode):
        if rescue is None:
            if verify and not manifests.accounts_for(manifest, "", manifests.stat_of(location, top)):
                raise RestoreBlocked([location])
            os.unlink(location)
        else:
            moved.append(_rescue(location, os.path.join(rescue, os.path.basename(location))))
        os.makedirs(location, exist_ok=True)
        return moved
    _empty(location, "", manifest, rescue, set(keep), moved, verify)
    return moved


def _empty(
    directory: str,
    rel: str,
    manifest: manifests.Manifest | None,
    rescue: str | None,
    keep: set[str],
    moved: list[Rescued],
    verify: bool,
) -> None:
    with os.scandir(directory) as scanned:
        entries = sorted(scanned, key=lambda e: e.name)
    for entry in entries:
        child = f"{rel}/{entry.name}" if rel else entry.name
        info = entry.stat(follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            _empty(entry.path, child, manifest, rescue, keep, moved, verify)
            try:
                os.rmdir(entry.path)
            except OSError:
                pass
            continue
        if child in keep:
            continue
        now = manifests.stat_of(entry.path, info)
        accounted = manifests.accounts_for(manifest, child, now)
        if rescue is None and verify and not accounted:
            raise RestoreBlocked([entry.path])
        if rescue is None or accounted:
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


class RestoreBlocked(Exception):
    """A restore would replace or remove files that Zest has no copy of. `paths` are those files, and nothing
    has been changed."""

    def __init__(self, paths: list[str]):
        super().__init__(f"restoring would replace or remove {len(paths)} file(s) that Zest has no copy of")
        self.paths = paths


def local_intact(entry: entries.Entry, index: FileIndex | None = None) -> bool:
    """Whether every `local=` file of `entry` is in its location with the content the entry records."""
    for path, f in entries.local_files(entry):
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                return False
            digest = index.raw_digest(path, os.stat(path)) if index is not None else hashing.digest_file(path)
        except OSError:
            return False
        if digest != f.digest:
            return False
    return True


def blocked(layout: Layout, entry: entries.Entry) -> list[str]:
    """The files that restoring `entry` would have to replace or remove and that Zest has no copy of.

    A file is one Zest has a copy of when its location's manifest is complete and lists it with the stat it has
    now. The `local=` files of the entry that are in place are left alone, so they aren't counted.
    """
    found: list[str] = []
    for location, files in entry.outputs:
        old = manifests.read(layout, location)
        kept = {f.rel for f in files if f.local}
        try:
            top = os.lstat(location)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(top.st_mode):
            if not manifests.accounts_for(old, "", manifests.stat_of(location, top)):
                found.append(location)
            continue
        for rel, info in sorted(manifests.scan(location).items()):
            if not rel or info.kind == manifests.DIR or rel in kept:
                continue
            if not manifests.accounts_for(old, rel, info):
                found.append(os.path.join(location, rel))
    return found


def restore(
    layout: Layout,
    entry: entries.Entry,
    run: str,
    entry_name: str,
    values: dict[str, tuple[tuple[str, str, str], ...]],
    index: FileIndex | None = None,
    force: bool = False,
) -> None:
    """Put the outputs of `entry` in place, location by location, and write each location's manifest.

    Before anything is changed, every file the restore would replace or remove is checked: one that Zest
    has no copy of stops the restore, unless `force`, which replaces or removes it. A location's manifest says it
    is being written until its files are in place. A file is checked again when it is about to be replaced or
    removed, so one edited since the first check stops the restore too. The `local=` files of the entry stay
    where they are.
    `values` are the (name, tag, text) triples behind each location's hash, by location. When `index` is given,
    it learns the digests of the files that were written, with their new stats.

    Raises:
        RestoreBlocked: a file Zest has no copy of is in the way and `force` isn't set. When a file edited after
            the first check stops a location, that location's manifest lists the files Zest wrote that are still
            in place, unchanged, and names no entry; no location is left being written.
        entries.EntryGone: the entry was removed or replaced by another invocation while it was being restored.
            The location being written is left with a manifest that lists what is in place and names no entry.
        OSError: a file can't be written.
    """
    if not force:
        stopped = blocked(layout, entry)
        if stopped:
            raise RestoreBlocked(stopped)
    for location, files in entry.outputs:
        old = manifests.read(layout, location)
        behind = values.get(location, ())
        manifests.begin(layout, location, run, behind)
        kept = {f.rel for f in files if f.local}
        root = next((f for f in files if not f.rel), None)
        try:
            if root is not None and root.kind == entries.FILE:
                _clear_file(location, old, not force)
            else:
                empty(layout, location, old, kept, destroy=True, verify=not force)
        except RestoreBlocked:
            # The files already removed are gone. The manifest lists what Zest wrote that is still in place and
            # unchanged, and names no entry, so the next run empties it and moves the edited file aside.
            manifests.finish(layout, location, run, behind, before=manifests.scan(location), old=old)
            raise
        try:
            try:
                _write(entry, location, files, index)
                if any(f.large is not None for f in files) and not entries.unchanged(entry):
                    raise entries.EntryGone(entry.path)
            except FileNotFoundError as e:
                if not os.path.exists(entry.path):
                    raise entries.EntryGone(entry.path) from e
                raise
        except entries.EntryGone:
            # What is in place was written by this restore. The manifest lists it as no entry's, so the next run
            # empties it without treating it as someone else's files.
            manifests.finish(layout, location, run, behind)
            raise
        manifests.finish(layout, location, run, behind, entry=entry_name)


def _clear_file(location: str, manifest: manifests.Manifest | None, verify: bool) -> None:
    """Make room for a file at `location`: remove what is there. With `verify`, whatever `manifest` doesn't show
    Zest wrote, unchanged, stops it with `RestoreBlocked`."""
    try:
        info = os.lstat(location)
    except FileNotFoundError:
        os.makedirs(os.path.dirname(location), exist_ok=True)
        return
    if stat.S_ISDIR(info.st_mode):
        _empty(location, "", manifest, None, set(), [], verify)
        os.rmdir(location)
        return
    if verify and not manifests.accounts_for(manifest, "", manifests.stat_of(location, info)):
        raise RestoreBlocked([location])
    os.unlink(location)


def _write(entry: entries.Entry, location: str, files: tuple[entries.StoredFile, ...], index: FileIndex | None) -> None:
    dirs: list[tuple[str, int]] = []
    for f in files:
        path = location if not f.rel else os.path.join(location, f.rel)
        if f.local:
            continue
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
