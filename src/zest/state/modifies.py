"""The before and after records of `@modifies` files (wiki Architecture §6, J29).

A run of a `@modifies` task changes the files its patterns match. A **state** is the content digest of every
matching file, taken as one set. A **record** says that a run found the files in its *before* state and left
them in its *after* state. Records are kept under `modifies/<task>/<key>/`, where `<key>` leaves out the files'
content. They are tiny and are never evicted, so a change isn't applied again however old it is:

- `records/<before digest>` holds one record, and the first one stored for a *before* state wins;
- `states/<state digest>` lists the path and content digest of each file of a state, and is shared by every
  record that mentions the state.

The files are stored as ordinary cache entries, which can be evicted. Each file is a location of the entry whose
only file is the location itself. There are two kinds of entry, under keys that can't be the same:

- the entry of a state (`state_key`) holds the files a run found before it started, so they can be put back;
- the entry of a run (`run_key`) is the entry its task's cache would hold: its result, its output locations
  and the files it left.
"""

import contextlib
import json
import os
import uuid
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from zest.state import atomic, entries, hashing, records, restore
from zest.state.fileindex import FileIndex
from zest.state.layout import Layout

FORMAT = 1  # a record or state listing of another format counts as missing


class FileState(NamedTuple):
    """One file of a state."""

    path: str
    """The file's absolute path."""
    digest: bytes
    """The content digest."""
    size: int
    """The size in bytes."""
    mode: int
    """The permission bits."""
    seen: hashing.StatKey
    """The stat the file had when it was hashed, which tells whether it changed before it was stored."""


class Snapshot(NamedTuple):
    """The files a task's patterns matched, with their content digests."""

    files: tuple[FileState, ...]
    """The files, sorted by path."""
    digest: str
    """The hex digest of the whole state."""


class Record(NamedTuple):
    """What a run of a `@modifies` task changed."""

    id: str
    """Names the record: the digest of its *before* state in hex."""
    before: tuple[tuple[str, str], ...]
    """The path and hex content digest of each file before the run, sorted by path."""
    after: tuple[tuple[str, str], ...]
    """The same after the run."""
    after_digest: str
    """The hex digest of the *after* state."""
    result: bytes
    """The run's result digest, which its dependants' keys see."""


def snapshot(index: FileIndex, paths: Iterable[str]) -> Snapshot:
    """Take the state of some files.

    Args:
        index: The file index, which saves reading files whose stat is unchanged.
        paths: The absolute paths of the files. One that has vanished meanwhile isn't part of the state.

    Returns:
        The files with their digests, and the digest of the set.
    """
    found = []
    for path in sorted(set(paths)):
        try:
            info = os.stat(path)
            digest = index.raw_digest(path, info)
        except OSError:
            continue
        found.append(FileState(path, digest, info.st_size, info.st_mode & 0o7777, hashing.stat_key(info)))
    return Snapshot(tuple(found), _state_digest([(f.path, f.digest.hex()) for f in found]))


def listing(state: Snapshot) -> tuple[tuple[str, str], ...]:
    """List the path and hex content digest of each file of a state.

    Args:
        state: The state.

    Returns:
        The pairs, sorted by path.
    """
    return tuple((f.path, f.digest.hex()) for f in state.files)


def _state_digest(files: Iterable[tuple[str, str]]) -> str:
    """Compute the digest of a set of files.

    Args:
        files: The path and hex content digest of each file, sorted by path.

    Returns:
        The hex digest.
    """
    parts = [hashing.frame(os.fsencode(path), bytes.fromhex(digest)) for path, digest in files]
    return hashing.digest_bytes(hashing.frame(*parts)).hex()


def state_key(key: str, state: str) -> str:
    """Make the key of the cache entry that holds the files of a state.

    Args:
        key: The hex of the run's cache key.
        state: The hex digest of the state.

    Returns:
        The hex key to store and look up the entry under.
    """
    return hashing.digest_bytes(f"modifies-state\0{key}\0{state}".encode()).hex()


def run_key(key: str, before: str, after: str) -> str:
    """Make the key of the cache entry of a run that took the files from one state to another.

    The key differs from that of the state entries even when `before` and `after` are the same state.

    Args:
        key: The hex of the run's cache key.
        before: The hex digest of the state before the run.
        after: The hex digest of the state after the run.

    Returns:
        The hex key to store and look up the entry under.
    """
    return hashing.digest_bytes(f"modifies-run\0{key}\0{before}\0{after}".encode()).hex()


def locations(state: Snapshot) -> tuple[entries.OutLocation, ...]:
    """Describe the files of a state as the outputs of an entry.

    Args:
        state: The state.

    Returns:
        One location for each file, whose only file is the location itself.
    """
    return tuple(
        entries.OutLocation(
            f.path,
            (entries.OutFile("", entries.FileKind.FILE, f.mode, f.size, f.digest, None, f.path, "", f.seen),),
        )
        for f in state.files
    )


def is_stored(layout: Layout, task_id: str, key: str, state: str) -> bool:
    """Say whether the entry that holds the files of a state is in the cache.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The hex of the run's cache key.
        state: The hex digest of the state.

    Returns:
        True when the entry exists.
    """
    return entries.read_header(layout, task_id, state_key(key, state)) is not None


def run_stored(layout: Layout, task_id: str, key: str, before: str, after: str) -> bool:
    """Say whether the entry of a run is in the cache.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The hex of the run's cache key.
        before: The hex digest of the state before the run.
        after: The hex digest of the state after the run.

    Returns:
        True when the entry exists.
    """
    return entries.read_header(layout, task_id, run_key(key, before, after)) is not None


def _directory(layout: Layout, task_id: str, key: str) -> str:
    """Find where the records of a run's key are kept.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The hex of the run's cache key.

    Returns:
        The directory under `modifies/`.
    """
    return layout.sub("modifies", task_id, key)


def record(layout: Layout, task_id: str, key: str, before: Snapshot, after: Snapshot, result: bytes) -> bool:
    """Record that a run found the files in one state and left them in another.

    The listings of both states are stored, then the record. The first record for a *before* state stays.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The hex of the run's cache key.
        before: The files before the run.
        after: The files after the run.
        result: The run's result digest.

    Returns:
        True when this call stored the record; False when the *before* state already had one.

    Raises:
        OSError: The records can't be written.
    """
    base = _directory(layout, task_id, key)
    os.makedirs(os.path.join(base, "states"), exist_ok=True)
    os.makedirs(os.path.join(base, "records"), exist_ok=True)
    for state in (before, after):
        listed = {"format": FORMAT, "files": [list(pair) for pair in listing(state)]}
        atomic.create_exclusive(os.path.join(base, "states", state.digest), json.dumps(listed).encode())
    body = {"format": FORMAT, "before": before.digest, "after": after.digest, "result": result.hex()}
    return atomic.create_exclusive(os.path.join(base, "records", before.digest), json.dumps(body).encode())


def read_state(layout: Layout, task_id: str, key: str, state: str) -> tuple[tuple[str, str], ...] | None:
    """Read the listing of a state.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The hex of the run's cache key.
        state: The hex digest of the state.

    Returns:
        The path and hex content digest of each file, or None when there is no readable listing.

    Raises:
        KeyError: A listing of the right format lacks its files.
        TypeError: A listing's files aren't pairs of strings.
    """
    raw = records.read_json(os.path.join(_directory(layout, task_id, key), "states", state), FORMAT)
    if raw is None:
        return None
    return tuple((path, digest) for path, digest in raw["files"])


def read_records(layout: Layout, task_id: str, key: str) -> list[Record]:
    """Read every record stored under a run's key.

    A record whose listings are missing isn't returned.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The hex of the run's cache key.

    Returns:
        The records, sorted by id.

    Raises:
        KeyError: A record of the right format lacks a field.
        TypeError: A field has the wrong type.
    """
    directory = os.path.join(_directory(layout, task_id, key), "records")
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError, NotADirectoryError:
        return []
    found = []
    for name in names:
        raw = records.read_json(os.path.join(directory, name), FORMAT)
        if raw is None:
            continue
        before = read_state(layout, task_id, key, raw["before"])
        after = read_state(layout, task_id, key, raw["after"])
        if before is None or after is None:
            continue
        found.append(Record(name, before, after, raw["after"], bytes.fromhex(raw["result"])))
    return found


def check_put_back(
    entry: entries.Entry,
    current: Mapping[str, str],
    target: Mapping[str, str],
    index: FileIndex,
    copy_stored: bool,
    force: bool = False,
) -> None:
    """Check that `put_back` can change the files of a state to the content of another, and change nothing.

    The entry has to hold every file that is written, and each file that has to be replaced or removed has to still
    have the content `current` says, with a copy of that content in the cache (`copy_stored`), unless `force`.

    Args:
        entry: The entry that holds the files of the target state, read with its data.
        current: The hex content digest of each file now, by path.
        target: The hex content digest each file should have, by path. A path that isn't in it is removed.
        index: The file index, which gives the digests of the files now.
        copy_stored: Whether the files that are replaced or removed are stored in the cache.
        force: Replace or remove files without checking them.

    Raises:
        entries.EntryGone: The entry has no file that the target state needs.
        restore.RestoreBlocked: A file to replace or remove has changed since `current` was read, or has no copy.
    """
    changes = _changed_paths(current, target)
    stored = {path: files for path, files in entry.outputs}
    if any(not stored.get(path) for path in changes if path in target):
        raise entries.EntryGone(entry.path)
    if force:
        return
    stopped = []
    for path in changes:
        there = _digest_now(path, index)
        if there != current.get(path) or (there is not None and not copy_stored):
            stopped.append(path)
    if stopped:
        raise restore.RestoreBlocked(stopped)


def put_back(
    entry: entries.Entry,
    current: Mapping[str, str],
    target: Mapping[str, str],
    index: FileIndex,
) -> None:
    """Change the files of a state to the content of another, writing only the files that differ.

    Call `check_put_back` first: this doesn't check the files it replaces or removes.

    Args:
        entry: The entry that holds the files of the target state, read with its data.
        current: The hex content digest of each file now, by path.
        target: The hex content digest each file should have, by path. A path that isn't in it is removed.
        index: The file index, which learns the digests of the files written.

    Raises:
        OSError: A file can't be written or removed.
    """
    stored = {path: files for path, files in entry.outputs}
    for path in _changed_paths(current, target):
        if path not in target:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            continue
        files = stored[path]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        scratch = f"{path}.zest-{uuid.uuid4().hex[:8]}"
        try:
            restore.create(entry, files[0], scratch)
            os.replace(scratch, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(scratch)
            raise
        digest = files[0].digest
        if digest is not None:
            index.record(path, hashing.stat_key(os.stat(path)), digest)


def _changed_paths(current: Mapping[str, str], target: Mapping[str, str]) -> list[str]:
    """Find the paths whose content differs between two states.

    `decide.differing` does the same for the decision function; the `state` layer doesn't import `core`.

    Args:
        current: The hex content digest of each file now, by path.
        target: The hex content digest each file should have, by path.

    Returns:
        The paths, sorted, that are missing from one of them or have a different digest.
    """
    return sorted(p for p in current.keys() | target.keys() if current.get(p) != target.get(p))


def _digest_now(path: str, index: FileIndex) -> str | None:
    """Find the content digest a file has now.

    Args:
        path: The file.
        index: The file index.

    Returns:
        The hex digest; None when there is no file, or it can't be read.
    """
    try:
        return index.raw_digest(path, os.stat(path)).hex()
    except OSError:
        return None
