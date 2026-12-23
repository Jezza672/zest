"""The manifest of each output location (wiki Architecture §6, J25).

A manifest holds the run and the task that wrote the location, a fresh identity and the stat and digest of each file Zest
put there.

A file is unchanged when its size, modification time and permissions are the recorded ones and so is its change
time. A change time also moves when only metadata does (an extended attribute, a hard link), so where it alone
differs the content is compared with the recorded digest.

A writer replaces the manifest with a "being written" one before it writes, and with the real one when it has
finished, so a location whose run was cut off never looks complete. Manifests are written under a temporary
name and moved into place.
"""

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import NamedTuple

from zest.state import atomic, entries, hashing, records
from zest.state.entries import FileKind
from zest.state.layout import Layout

FORMAT = 3  # a manifest of another format counts as missing


class ManifestState(StrEnum):
    """Whether the run that writes a location has finished."""

    BEING_WRITTEN = "being-written"
    WRITTEN = "written"


class FileStat(NamedTuple):
    """What the manifest holds for one path below a location."""

    kind: FileKind
    """Whether it is a file, a link or a directory."""
    size: int
    """The size in bytes."""
    mtime_ns: int
    """The modification time in nanoseconds."""
    mode: int
    """The permission bits."""
    target: str = ""
    """For a symbolic link, the text it holds."""
    ctime_ns: int = 0
    """For a file, its change time in nanoseconds."""
    digest: str = ""
    """For a file, the hex of its content digest; empty when it isn't known."""
    local: bool = False
    """For a file, whether it is a `local=` output, which no entry holds a copy of."""


class Manifest(NamedTuple):
    """The record of one output location."""

    identity: str
    """A new value on every write."""
    state: ManifestState
    """Whether the run that writes the location has finished."""
    run: str
    """The run that wrote the location."""
    task: str
    """The full path of the task that wrote the location: its Zestfile's absolute path, a colon and its name."""
    entry: str | None
    """The cache entry the location holds; None when the run stored none."""
    values: tuple[tuple[str, str, str], ...]
    """The (name, tag, text) triples behind the location's hash.

    The tag is the kind of value, which tells `"1"` from `1`.
    """
    files: dict[str, FileStat]
    """The stat of each path below the location; the path is empty for a location that is itself a file."""


def path_of(layout: Layout, location: str) -> str:
    """Find where the manifest of an output location is kept.

    Args:
        layout: The project's `.zest/`.
        location: The location's absolute path.

    Returns:
        The path under `state/outputs/`, named by a hash of the normalised location.
    """
    name = hashlib.sha256(os.fsencode(os.path.normpath(location))).hexdigest()[:32]
    return layout.sub("state", "outputs", name)


def nearest(layout: Layout, path: str) -> tuple[str, Manifest] | None:
    """Find the output location that holds a path, by walking up from the path until a manifest is found.

    Args:
        layout: The project's `.zest/`.
        path: An absolute path: an output location, or a file or directory below one.

    Returns:
        The location's absolute path and its manifest; None when no directory from `path` up to the root of
        the file system has a manifest.
    """
    current = os.path.normpath(path)
    while True:
        found = read(layout, current)
        if found is not None:
            return current, found
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def covers(location: str, manifest: Manifest, path: str) -> bool:
    """Say whether a manifest lists a path, so that the run that wrote the location wrote that path.

    Args:
        location: The output location's absolute path.
        manifest: The location's manifest.
        path: The absolute path, which is the location or below it.

    Returns:
        True when the path is the location itself or one of the paths the manifest lists. A directory counts
        when the manifest lists it.
    """
    rel = os.path.relpath(path, location)
    return rel == "." or rel.replace(os.sep, "/") in manifest.files


def scan(location: str) -> dict[str, FileStat]:
    """Read the stat of everything in an output location, by path relative to it.

    A location that is a file or a link has the one path `""`; one that doesn't exist has none. Links aren't
    followed.

    Args:
        location: The location's absolute path.

    Returns:
        The stat of each path, keyed by its path relative to the location.
    """
    found: dict[str, FileStat] = {}
    try:
        top = os.lstat(location)
    except FileNotFoundError:
        return found
    if not stat.S_ISDIR(top.st_mode):
        found[""] = stat_of(location, top)
        return found
    found[""] = stat_of(location, top)
    todo = [("", location)]
    while todo:
        rel, directory = todo.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                child = f"{rel}/{entry.name}" if rel else entry.name
                info = entry.stat(follow_symlinks=False)
                found[child] = stat_of(entry.path, info)
                if stat.S_ISDIR(info.st_mode):
                    todo.append((child, entry.path))
    return found


def stat_of(path: str, info: os.stat_result) -> FileStat:
    """Make the manifest's record of a path from its stat.

    Args:
        path: The path, which is read for the text of a link.
        info: The path's `os.lstat` result.

    Returns:
        The record. A file's digest is left empty.
    """
    if stat.S_ISLNK(info.st_mode):
        return FileStat(FileKind.LINK, 0, info.st_mtime_ns, 0, os.readlink(path))
    if stat.S_ISDIR(info.st_mode):
        return FileStat(FileKind.DIR, 0, 0, stat.S_IMODE(info.st_mode))
    return FileStat(
        FileKind.FILE, info.st_size, info.st_mtime_ns, stat.S_IMODE(info.st_mode), ctime_ns=info.st_ctime_ns
    )


def recorded_location(path: str) -> str | None:
    """Read which output location a manifest file is for.

    Args:
        path: A file under `state/outputs/`.

    Returns:
        The location's absolute path; None when the file is missing, doesn't parse or is of another format.
    """
    raw = records.read_json(path, FORMAT)
    return None if raw is None else raw["location"]


def read(layout: Layout, location: str) -> Manifest | None:
    """Read the manifest of an output location.

    Args:
        layout: The project's `.zest/`.
        location: The location's absolute path.

    Returns:
        The manifest; None when it has none, its bytes don't parse or it is of another format.
    """
    raw = records.read_json(path_of(layout, location), FORMAT)
    if raw is None:
        return None
    return Manifest(
        raw["identity"],
        ManifestState(raw["state"]),
        raw["run"],
        raw["task"],
        raw["entry"],
        tuple((n, g, t) for n, g, t in raw["values"]),
        {rel: FileStat(FileKind(item[0]), *item[1:]) for rel, item in raw["files"].items()},
    )


def _write(layout: Layout, location: str, manifest: Manifest) -> Manifest:
    """Write the manifest of an output location, replacing the one there.

    Args:
        layout: The project's `.zest/`.
        location: The location's absolute path.
        manifest: What to write.

    Returns:
        `manifest`.
    """
    raw = {
        "format": FORMAT,
        "location": os.path.normpath(location),
        "identity": manifest.identity,
        "state": manifest.state,
        "run": manifest.run,
        "task": manifest.task,
        "entry": manifest.entry,
        "values": manifest.values,
        "files": manifest.files,
    }
    path = path_of(layout, location)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic.write_atomic(path, json.dumps(raw).encode())
    return manifest


def begin(
    layout: Layout, location: str, run: str, task: str, values: tuple[tuple[str, str, str], ...] = ()
) -> Manifest:
    """Replace the manifest of an output location with one that says it is being written, under a new identity.

    Args:
        layout: The project's `.zest/`.
        location: The location's absolute path.
        run: The run that writes it.
        task: The full path of the task that writes it.
        values: The (name, tag, text) triples behind the location's hash.

    Returns:
        The manifest that was written.
    """
    return _write(
        layout, location, Manifest(uuid.uuid4().hex, ManifestState.BEING_WRITTEN, run, task, None, values, {})
    )


def finish(
    layout: Layout,
    location: str,
    run: str,
    task: str,
    values: tuple[tuple[str, str, str], ...] = (),
    entry: str | None = None,
    before: dict[str, FileStat] | None = None,
    old: Manifest | None = None,
    known: Mapping[str, tuple[hashing.StatKey, bytes]] | None = None,
    local: Sequence[str] = (),
) -> Manifest:
    """Replace the manifest of an output location with one that lists what is there now, under a new identity.

    With `before`, only the paths that are new or whose stat differs from it are listed, and so are the paths
    `old` accounts for: what the run wrote, and what an earlier run wrote that is still as it left it, when the
    location held files of someone else's.

    Args:
        layout: The project's `.zest/`.
        location: The location's absolute path.
        run: The run that wrote it.
        task: The full path of the task that wrote it.
        values: The (name, tag, text) triples behind the location's hash.
        entry: The cache entry the location holds; None when the run stored none.
        before: A `scan` of the location from before the run.
        old: The manifest the location had before the run.
        known: Digests that are already computed, by absolute path, each with the stat the file had when it was
            hashed. A file that isn't in it, or whose stat differs, is read.
        local: The `@cached(local=...)` patterns of the run.

    Returns:
        The manifest that was written.
    """
    files: dict[str, FileStat] = {}
    for rel, info in scan(location).items():
        path = _below(location, rel)
        if before is not None:
            then = before.get(rel)
            # The change time is left out: a change of metadata alone doesn't make a file the run's.
            untouched = then is not None and then[:5] == info[:5]
            recorded = recorded_as(old, rel, path, info)
            if recorded is not None:
                if untouched:
                    info = recorded._replace(ctime_ns=info.ctime_ns)
            elif untouched:
                continue
        if info.kind == FileKind.FILE and not info.digest:
            marked = bool(rel) and entries.is_local(rel, local)
            info = info._replace(digest=_digest(path, info, known), local=marked)
        files[rel] = info
    return record(layout, location, run, task, values, entry, files)


def record(
    layout: Layout,
    location: str,
    run: str,
    task: str,
    values: tuple[tuple[str, str, str], ...],
    entry: str | None,
    files: dict[str, FileStat],
) -> Manifest:
    """Replace the manifest of an output location with a complete one that lists given files, under a new identity.

    Args:
        layout: The project's `.zest/`.
        location: The location's absolute path.
        run: The run that wrote it.
        task: The full path of the task that wrote it.
        values: The (name, tag, text) triples behind the location's hash.
        entry: The cache entry the location holds; None when the run stored none.
        files: The stat of each path below the location.

    Returns:
        The manifest that was written.
    """
    return _write(layout, location, Manifest(uuid.uuid4().hex, ManifestState.WRITTEN, run, task, entry, values, files))


def _below(location: str, rel: str) -> str:
    """Join a location and a path relative to it.

    Args:
        location: The location's absolute path.
        rel: The path relative to it; empty for the location itself.

    Returns:
        The absolute path.
    """
    return os.path.join(location, rel) if rel else location


def _digest(path: str, info: FileStat, known: Mapping[str, tuple[hashing.StatKey, bytes]] | None) -> str:
    """Find the hex digest of a file, taking it from `known` when the stat there matches, else reading the file.

    Args:
        path: The file.
        info: The file's stat now.
        known: Digests already computed, each with the stat the file had when it was hashed.

    Returns:
        The digest in hex; empty when the file can't be read.
    """
    found = (known or {}).get(path)
    if found is not None:
        (size, mtime_ns, ctime_ns, *_), digest = found
        if (size, mtime_ns, ctime_ns) == (info.size, info.mtime_ns, info.ctime_ns):
            return digest.hex()
    try:
        return hashing.digest_file(path).hex()
    except OSError:
        return ""


def same(then: FileStat, path: str, now: FileStat) -> bool:
    """Say whether a file, link or directory is the one a manifest records.

    Args:
        then: The manifest's record.
        path: The path.
        now: The path's stat now.

    Returns:
        True when the kind, size, modification time, mode and link target match. For a file whose change time
        differs, the digest decides, so a file that is read and found to match is still the same. False when that
        file can't be read.
    """
    if (then.kind, then.size, then.mtime_ns, then.mode, then.target) != now[:5]:
        return False
    if now.kind != FileKind.FILE or then.ctime_ns == now.ctime_ns:
        return True
    try:
        return bool(then.digest) and hashing.digest_file(path).hex() == then.digest
    except OSError:
        return False


def matches(location: str, manifest: Manifest) -> bool:
    """Say whether an output location holds exactly what its manifest lists, unchanged.

    Args:
        location: The location's absolute path.
        manifest: The location's manifest.

    Returns:
        True when the location has the same paths as the manifest and each is unchanged.
    """
    found = scan(location)
    return found.keys() == manifest.files.keys() and all(
        same(manifest.files[rel], _below(location, rel), now) for rel, now in found.items()
    )


def still_there(location: str, manifest: Manifest | None) -> dict[str, FileStat]:
    """Find the paths a manifest accounts for that are in an output location now, unchanged, as it records them.

    Args:
        location: The location's absolute path.
        manifest: The location's manifest; None when it has none.

    Returns:
        The manifest's record of each such path.
    """
    if manifest is None:
        return {}
    return {
        rel: manifest.files[rel]
        for rel, now in scan(location).items()
        if accounts_for(manifest, rel, _below(location, rel), now)
    }


def clashes(manifest: Manifest | None, values: tuple[tuple[str, str, str], ...]) -> bool:
    """Say whether a manifest was written for other values, so that two sets of values share the location's hash.

    Values are compared by name, tag and text, so `"1"` and `1` differ, and in any order. A location with no
    manifest, or one that records no values, doesn't clash.

    Args:
        manifest: The location's manifest; None when it has none.
        values: The (name, tag, text) triples behind the same location for the run being planned.

    Returns:
        True when the manifest records values and they differ from `values`.
    """
    if manifest is None or not manifest.values:
        return False
    return set(manifest.values) != set(values)


def recorded_as(manifest: Manifest | None, rel: str, path: str, now: FileStat) -> FileStat | None:
    """Find the stat a manifest records for a path, when it shows that Zest wrote the path and that it is unchanged.

    Args:
        manifest: The location's manifest, None when it has none.
        rel: The path relative to the location.
        path: The path as an absolute path.
        now: The stat the path has now.

    Returns:
        The recorded stat, or None when the manifest isn't complete or doesn't record the path as it is now.
    """
    if manifest is None or manifest.state != ManifestState.WRITTEN:
        return None
    then = manifest.files.get(rel)
    if then is None or then.kind != now.kind:
        return None
    return then if now.kind == FileKind.DIR or same(then, path, now) else None


def accounts_for(manifest: Manifest | None, rel: str, path: str, now: FileStat) -> bool:
    """Say whether a manifest shows that Zest wrote a path and that it is unchanged.

    That holds when the manifest is complete and records the path as it is.

    Args:
        manifest: The location's manifest; None when it has none.
        rel: The path relative to the location.
        path: The path's absolute path.
        now: The path's stat now.

    Returns:
        True when the manifest is complete, records the path with the same kind and the path is unchanged.
    """
    return recorded_as(manifest, rel, path, now) is not None


def has_copy(manifest: Manifest | None, rel: str, path: str, now: FileStat) -> bool:
    """Say whether Zest wrote a path, it is unchanged and it isn't a `local=` output.

    Removing such a path loses nothing Zest can't give back.

    Args:
        manifest: The location's manifest; None when it has none.
        rel: The path relative to the location.
        path: The path's absolute path.
        now: The path's stat now.

    Returns:
        True when the manifest accounts for the path and the path isn't a `local=` output.
    """
    recorded = recorded_as(manifest, rel, path, now)
    return recorded is not None and not recorded.local
