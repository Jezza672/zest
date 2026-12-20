"""Putting a location in the state a run needs (wiki Architecture §6, J32, J36).

Emptying `out` before a run moves what Zest didn't write to `.zest/rescued/`; it deletes only files the manifest
shows Zest wrote and that are unchanged. Restoring an entry replaces or removes a file only when Zest has a
copy of it: the manifest shows Zest wrote it, it is unchanged and it isn't a `local=` output. Any other file stops
the restore, before anything is changed, unless the restore is forced. Large files are cloned from the entry, never hard linked.
"""

import contextlib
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

    With `verify` (and `destroy`), a file or link that Zest has no copy of isn't deleted: the call raises
    `RestoreBlocked` naming it, after deleting what came before it.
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
            if verify and not manifests.has_copy(manifest, "", location, manifests.stat_of(location, top)):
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
                pass  # the directory still holds files that are kept, so it stays
            continue
        if child in keep:
            continue
        now = manifests.stat_of(entry.path, info)
        if rescue is None and verify and not manifests.has_copy(manifest, child, entry.path, now):
            raise RestoreBlocked([entry.path])
        if rescue is None or manifests.accounts_for(manifest, child, entry.path, now):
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

    def __init__(self, paths: list[str]) -> None:
        super().__init__(f"restoring would replace or remove {len(paths)} file(s) that Zest has no copy of")
        self.paths = paths


def local_intact(entry: entries.Entry, index: FileIndex | None = None) -> bool:
    """Whether every `local=` file of `entry` is in its location with the content and permissions the entry
    records, reached through real directories from the location down."""
    for location, files in entry.outputs:
        for f in files:
            if not f.local:
                continue
            path = location
            try:
                for part in f.rel.split("/"):
                    if not stat.S_ISDIR(os.lstat(path).st_mode):
                        return False
                    path = os.path.join(path, part)
                info = os.lstat(path)
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != f.mode:
                    return False
                if _digest_of(path, index) != f.digest:
                    return False
            except OSError:
                return False
    return True


def _digest_of(path: str, index: FileIndex | None) -> bytes:
    return index.raw_digest(path, os.stat(path)) if index is not None else hashing.digest_file(path)


def blocked(layout: Layout, entry: entries.Entry) -> list[str]:
    """The files that restoring `entry` would have to replace or remove and that Zest has no copy of.

    Zest has a copy of a file when its location's manifest is complete and records it as it is now, and not as a
    `local=` output. The `local=` files of the entry that are in place are left alone, so they aren't counted.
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
            if not manifests.has_copy(old, "", location, manifests.stat_of(location, top)):
                found.append(location)
            continue
        for rel, info in sorted(manifests.scan(location).items()):
            if not rel or info.kind == entries.FileKind.DIR or rel in kept:
                continue
            path = os.path.join(location, rel)
            if not manifests.has_copy(old, rel, path, info):
                found.append(path)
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
    is being written until its files are in place, and lists the files as the restore wrote them. A file is checked
    again when it is about to be removed, and nothing is written over a file that arrives after that, so one edited
    or added since the first check stops the restore too. The `local=` files of the entry stay where they are.
    `values` are the (name, tag, text) triples behind each location's hash, by location. When `index` is given,
    it learns the digests of the files that were written, with their new stats.

    A location the restore doesn't finish is left with a manifest that names no entry and lists what the restore
    wrote and what was there before that is still unchanged.

    Raises:
        RestoreBlocked: a file Zest has no copy of is in the way and `force` isn't set.
        entries.EntryGone: the entry was removed or replaced by another invocation while it was being restored.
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
        written: dict[str, manifests.FileStat] = {}
        try:
            if root is not None and root.kind == entries.FileKind.FILE:
                _clear_file(location, old, not force)
            else:
                empty(layout, location, old, kept, destroy=True, verify=not force)
            try:
                _write(entry, location, files, index, force, written)
                if not entries.unchanged(entry):
                    raise entries.EntryGone(entry.path)
            except FileNotFoundError as e:
                if not os.path.exists(entry.path):
                    raise entries.EntryGone(entry.path) from e
                raise
            _record_local(location, files, old, index, written)
        except BaseException:
            # A manifest that can't be written stays "being written", and the first error is the one to report.
            with contextlib.suppress(OSError):
                there = manifests.still_there(location, old) | written
                manifests.record(layout, location, run, behind, None, there)
            raise
        manifests.record(layout, location, run, behind, entry_name, written)


def _record_local(
    location: str,
    files: tuple[entries.StoredFile, ...],
    old: manifests.Manifest | None,
    index: FileIndex | None,
    written: dict[str, manifests.FileStat],
) -> None:
    """Add to `written` the `local=` files that stay in place: the ones `old` accounts for or whose content is the
    entry's."""
    for f in files:
        if not f.local:
            continue
        path = os.path.join(location, f.rel)
        try:
            now = manifests.stat_of(path, os.lstat(path))
        except FileNotFoundError:
            continue
        if old is not None and manifests.accounts_for(old, f.rel, path, now):
            written[f.rel] = now._replace(digest=old.files[f.rel].digest, local=True)
        elif now.kind == entries.FileKind.FILE and f.digest is not None and _digest_of(path, index) == f.digest:
            written[f.rel] = now._replace(digest=f.digest.hex(), local=True)


def _clear_file(location: str, manifest: manifests.Manifest | None, verify: bool) -> None:
    """Make room for a file at `location`: remove what is there. With `verify`, whatever Zest has no copy of stops
    it with `RestoreBlocked`."""
    try:
        info = os.lstat(location)
    except FileNotFoundError:
        os.makedirs(os.path.dirname(location), exist_ok=True)
        return
    if stat.S_ISDIR(info.st_mode):
        _empty(location, "", manifest, None, set(), [], verify)
        os.rmdir(location)
        return
    if verify and not manifests.has_copy(manifest, "", location, manifests.stat_of(location, info)):
        raise RestoreBlocked([location])
    os.unlink(location)


def _write(
    entry: entries.Entry,
    location: str,
    files: tuple[entries.StoredFile, ...],
    index: FileIndex | None,
    force: bool,
    written: dict[str, manifests.FileStat],
) -> None:
    """Write the files of one location, adding to `written` each path as it is once it is in place.

    Every file and link is created anew. Without `force`, one that is there already stops with `RestoreBlocked`.
    """
    dirs: list[tuple[str, str, int]] = []
    try:
        for f in files:
            path = location if not f.rel else os.path.join(location, f.rel)
            if f.local:
                continue
            if f.kind == entries.FileKind.DIR:
                os.makedirs(path, exist_ok=True)
                dirs.append((f.rel, path, f.mode))
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if force:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
            _create(entry, f, path)
            now = manifests.stat_of(path, os.lstat(path))
            written[f.rel] = now._replace(digest=(f.digest or b"").hex()) if f.kind == entries.FileKind.FILE else now
            if index is not None and f.digest is not None:
                index.record(path, stat_key(os.stat(path)), f.digest, f.fingerprint)
        for _, path, mode in reversed(dirs):
            os.chmod(path, mode)
    except (FileExistsError, NotADirectoryError) as e:
        if force:
            raise
        raise RestoreBlocked([e.filename2 or e.filename]) from e
    finally:
        for rel, path, _ in dirs:
            with contextlib.suppress(OSError):
                written[rel] = manifests.stat_of(path, os.lstat(path))


def _create(entry: entries.Entry, f: entries.StoredFile, path: str) -> None:
    """Create the file or link `f` at `path`, which must not exist. A file that can't be written in full is removed."""
    if f.kind == entries.FileKind.LINK:
        os.symlink(f.target, path)
        return
    try:
        if f.large is not None:
            adapter.clone_file(entries.large_path(entry, f.large), path)
        elif f.inline is not None:
            offset, length = f.inline
            with open(path, "xb") as out:
                out.write(entry.data[offset : offset + length])
        os.chmod(path, f.mode)
    except FileExistsError:
        raise
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
