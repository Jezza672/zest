"""One manifest per output location (wiki Architecture §6, J25): the run that wrote it, a fresh identity and the
stat of each file Zest put there.

A writer replaces the manifest with a "being written" one before it writes, and with the real one when it has
finished, so a location whose run was cut off never looks complete. Manifests are written under a temporary
name and moved into place.
"""

import hashlib
import json
import os
import stat
import uuid
from typing import NamedTuple

from zest.state import atomic
from zest.state.layout import Layout

FORMAT = 1  # a manifest of another format counts as missing

BEING_WRITTEN = "being-written"
WRITTEN = "written"

# FileStat.kind
FILE = "file"
LINK = "link"
DIR = "dir"


class FileStat(NamedTuple):
    """What the manifest holds for one path below a location: its kind, size, modification time in
    nanoseconds, permission bits, and for a symbolic link the text it holds."""

    kind: str
    size: int
    mtime_ns: int
    mode: int
    target: str = ""


class Manifest(NamedTuple):
    """The record of one output location. `identity` is new on every write. `entry` names the cache entry the
    location holds, None when the run stored none. `values` are the (name, tag, text) triples behind the
    location's hash, `tag` being the kind of value, which tells `"1"` from `1`, and `files` maps each path below
    the location (`""` for a location that is itself a file) to its stat."""

    identity: str
    state: str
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
        return FileStat(LINK, 0, info.st_mtime_ns, 0, os.readlink(path))
    if stat.S_ISDIR(info.st_mode):
        return FileStat(DIR, 0, 0, stat.S_IMODE(info.st_mode))
    return FileStat(FILE, info.st_size, info.st_mtime_ns, stat.S_IMODE(info.st_mode))


def read(layout: Layout, location: str) -> Manifest | None:
    """The manifest of `location`, or None when it has none or the file can't be read."""
    try:
        with open(path_of(layout, location), "rb") as f:
            raw = json.load(f)
        if raw["format"] != FORMAT:
            return None
        return Manifest(
            raw["identity"],
            raw["state"],
            raw["run"],
            raw["entry"],
            tuple((n, g, t) for n, g, t in raw["values"]),
            {rel: FileStat(*item) for rel, item in raw["files"].items()},
        )
    except OSError, ValueError, KeyError, TypeError:
        return None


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
    return _write(layout, location, Manifest(uuid.uuid4().hex, BEING_WRITTEN, run, None, values, {}))


def finish(
    layout: Layout,
    location: str,
    run: str,
    values: tuple[tuple[str, str, str], ...] = (),
    entry: str | None = None,
    before: dict[str, FileStat] | None = None,
    old: Manifest | None = None,
) -> Manifest:
    """Replace the manifest of `location` with one that lists what is there now, under a new identity.

    With `before`, a `scan` of the location from before the run, only the paths that are new or whose stat
    differs from it are listed, and so are the paths `old` accounts for: what the run wrote, and what an earlier
    run wrote that is still as it left it, when the location held files of someone else's."""
    files = scan(location)
    if before is not None:
        files = {rel: info for rel, info in files.items() if before.get(rel) != info or accounts_for(old, rel, info)}
    return _write(layout, location, Manifest(uuid.uuid4().hex, WRITTEN, run, entry, values, files))


def clashes(manifest: Manifest | None, values: tuple[tuple[str, str, str], ...]) -> bool:
    """Whether `manifest` was written for other values than `values`, the (name, tag, text) triples behind the
    same location, so that two sets of values share the location's hash.

    Values are compared by name, tag and text, so `"1"` and `1` differ, and in any order. A location with no
    manifest, or one that records no values, doesn't clash.
    """
    if manifest is None or not manifest.values:
        return False
    return set(manifest.values) != set(values)


def accounts_for(manifest: Manifest | None, rel: str, now: FileStat) -> bool:
    """Whether `manifest` shows that Zest wrote the path `rel` below its location and that it is unchanged: the
    manifest is complete and holds the same kind, size, time, permissions and link text."""
    if manifest is None or manifest.state != WRITTEN:
        return False
    then = manifest.files.get(rel)
    if then is None or then.kind != now.kind:
        return False
    if now.kind == DIR:
        return True
    return then == now
