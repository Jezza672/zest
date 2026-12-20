"""One manifest per output location (wiki Architecture §6, J25): the run that wrote it, a fresh identity and the
stat and digest of each file Zest put there.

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

FORMAT = 2  # a manifest of another format counts as missing


class ManifestState(StrEnum):
    """Whether the run that writes a location has finished."""

    BEING_WRITTEN = "being-written"
    WRITTEN = "written"


class FileStat(NamedTuple):
    """What the manifest holds for one path below a location: its kind, size, modification time in
    nanoseconds, permission bits, and for a symbolic link the text it holds. A file also has its change time, the
    hex of its content digest (`""` when it isn't known) and whether it is a `local=` output, which no entry
    holds a copy of."""

    kind: FileKind
    size: int
    mtime_ns: int
    mode: int
    target: str = ""
    ctime_ns: int = 0
    digest: str = ""
    local: bool = False


class Manifest(NamedTuple):
    """The record of one output location. `identity` is new on every write. `entry` names the cache entry the
    location holds, None when the run stored none. `values` are the (name, tag, text) triples behind the
    location's hash, `tag` being the kind of value, which tells `"1"` from `1`, and `files` maps each path below
    the location (`""` for a location that is itself a file) to its stat."""

    identity: str
    state: ManifestState
    run: str
    entry: str | None
    values: tuple[tuple[str, str, str], ...]
    files: dict[str, FileStat]


def path_of(layout: Layout, location: str) -> str:
    """Where the manifest of `location`, an absolute path, is kept."""
    name = hashlib.sha256(os.fsencode(os.path.normpath(location))).hexdigest()[:32]
    return layout.sub("state", "outputs", name)


def scan(location: str) -> dict[str, FileStat]:
    """The stat of everything in `location`, by path relative to it. A location that is a file or a link has
    the one path `""`; one that doesn't exist has none. Links aren't followed."""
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
    if stat.S_ISLNK(info.st_mode):
        return FileStat(FileKind.LINK, 0, info.st_mtime_ns, 0, os.readlink(path))
    if stat.S_ISDIR(info.st_mode):
        return FileStat(FileKind.DIR, 0, 0, stat.S_IMODE(info.st_mode))
    return FileStat(
        FileKind.FILE, info.st_size, info.st_mtime_ns, stat.S_IMODE(info.st_mode), ctime_ns=info.st_ctime_ns
    )


def read(layout: Layout, location: str) -> Manifest | None:
    """The manifest of `location`.

    Args:
        layout: The `.zest/` directory.
        location: The output location, an absolute path.

    Returns:
        The manifest, or None when there is none, or its bytes don't parse or are of another format.
    """
    raw = records.read_json(path_of(layout, location), FORMAT)
    if raw is None:
        return None
    return Manifest(
        raw["identity"],
        ManifestState(raw["state"]),
        raw["run"],
        raw["entry"],
        tuple((n, g, t) for n, g, t in raw["values"]),
        {rel: FileStat(FileKind(item[0]), *item[1:]) for rel, item in raw["files"].items()},
    )


def _write(layout: Layout, location: str, manifest: Manifest) -> Manifest:
    raw = {
        "format": FORMAT,
        "location": os.path.normpath(location),
        "identity": manifest.identity,
        "state": manifest.state,
        "run": manifest.run,
        "entry": manifest.entry,
        "values": manifest.values,
        "files": manifest.files,
    }
    path = path_of(layout, location)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic.write_atomic(path, json.dumps(raw).encode())
    return manifest


def begin(layout: Layout, location: str, run: str, values: tuple[tuple[str, str, str], ...] = ()) -> Manifest:
    """Replace the manifest of `location` with one that says it is being written by `run`, under a new
    identity."""
    return _write(layout, location, Manifest(uuid.uuid4().hex, ManifestState.BEING_WRITTEN, run, None, values, {}))


def finish(
    layout: Layout,
    location: str,
    run: str,
    values: tuple[tuple[str, str, str], ...] = (),
    entry: str | None = None,
    before: dict[str, FileStat] | None = None,
    old: Manifest | None = None,
    known: Mapping[str, tuple[hashing.StatKey, bytes]] | None = None,
    local: Sequence[str] = (),
) -> Manifest:
    """Replace the manifest of `location` with one that lists what is there now, under a new identity.

    With `before`, a `scan` of the location from before the run, only the paths that are new or whose stat
    differs from it are listed, and so are the paths `old` accounts for: what the run wrote, and what an earlier
    run wrote that is still as it left it, when the location held files of someone else's.

    `known` holds digests that are already computed, by absolute path, each with the stat the file had when it was
    hashed. A file that isn't in it, or whose stat differs, is read. `local` are the `@cached(local=...)`
    patterns of the run.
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
    return record(layout, location, run, values, entry, files)


def record(
    layout: Layout,
    location: str,
    run: str,
    values: tuple[tuple[str, str, str], ...],
    entry: str | None,
    files: dict[str, FileStat],
) -> Manifest:
    """Replace the manifest of `location` with a complete one that lists `files`, under a new identity."""
    return _write(layout, location, Manifest(uuid.uuid4().hex, ManifestState.WRITTEN, run, entry, values, files))


def _below(location: str, rel: str) -> str:
    return os.path.join(location, rel) if rel else location


def _digest(path: str, info: FileStat, known: Mapping[str, tuple[hashing.StatKey, bytes]] | None) -> str:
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
    """Whether the file, link or directory at `path`, whose stat is `now`, is the one `then` records."""
    if (then.kind, then.size, then.mtime_ns, then.mode, then.target) != now[:5]:
        return False
    if now.kind != FileKind.FILE or then.ctime_ns == now.ctime_ns:
        return True
    try:
        return bool(then.digest) and hashing.digest_file(path).hex() == then.digest
    except OSError:
        return False


def matches(location: str, manifest: Manifest) -> bool:
    """Whether `location` holds exactly what `manifest` lists, unchanged."""
    found = scan(location)
    return found.keys() == manifest.files.keys() and all(
        same(manifest.files[rel], _below(location, rel), now) for rel, now in found.items()
    )


def still_there(location: str, manifest: Manifest | None) -> dict[str, FileStat]:
    """The paths `manifest` accounts for that are in `location` now, unchanged, as it records them."""
    if manifest is None:
        return {}
    return {
        rel: manifest.files[rel]
        for rel, now in scan(location).items()
        if accounts_for(manifest, rel, _below(location, rel), now)
    }


def clashes(manifest: Manifest | None, values: tuple[tuple[str, str, str], ...]) -> bool:
    """Whether `manifest` was written for other values than `values`, the (name, tag, text) triples behind the
    same location, so that two sets of values share the location's hash.

    Values are compared by name, tag and text, so `"1"` and `1` differ, and in any order. A location with no
    manifest, or one that records no values, doesn't clash.
    """
    if manifest is None or not manifest.values:
        return False
    return set(manifest.values) != set(values)


def recorded_as(manifest: Manifest | None, rel: str, path: str, now: FileStat) -> FileStat | None:
    """The stat `manifest` records for the path `rel` below its location, when it shows that Zest wrote the path
    and that it is unchanged.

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
    """Whether `manifest` shows that Zest wrote the path `rel` below its location, which is at `path` with the stat
    `now`, and that it is unchanged: the manifest is complete and records it as it is."""
    return recorded_as(manifest, rel, path, now) is not None


def has_copy(manifest: Manifest | None, rel: str, path: str, now: FileStat) -> bool:
    """Whether Zest wrote the path, it is unchanged and it isn't a `local=` output, so that removing it loses
    nothing Zest can't give back."""
    recorded = recorded_as(manifest, rel, path, now)
    return recorded is not None and not recorded.local
