"""Cache entries: the format, storing and publishing, and header-only lookups (wiki Architecture §6, J26).

An entry is `cache/<task>/<key>`, where `<task>` is the digest of the task's full path and `<key>` the hex of
its cache key. It holds a header, then the pickled return value, the run's key components and the outputs:
files, symlinks, empty directories and permissions. Small output files are kept inside the entry, so an entry
is a single file when every output is small. A directory holds the entry file and the large files, kept
apart so that they can be cloned.

An entry is written under `tmp/` and published whole: a file by a hard link and a directory by a rename.
Both fail when the name exists, and then the new entry is discarded, so the first one stored wins. Published
entries aren't rewritten; their modification time is their last use.
"""

import fnmatch
import json
import os
import shutil
import struct
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from enum import StrEnum
from typing import BinaryIO, NamedTuple

from zest.platform import adapter
from zest.state import atomic, records
from zest.state.hashing import stat_key
from zest.state.layout import Layout

MAGIC = b"ZENT"
VERSION = 1
PREFIX = struct.Struct(">4sHI")  # magic, format version, length of the header
LARGE = 1 << 20  # an output file at least this big is kept apart from the entry file
BLOCK = 4096  # what an entry is charged per started block


class FileKind(StrEnum):
    """What an output path is, as recorded in manifests and entries."""

    FILE = "file"
    LINK = "link"
    DIR = "dir"


class Storage(StrEnum):
    """Where an entry keeps a file's content.

    That is not at all (`@cached(local=...)`), in a separate large file, or inline in the entry's data section.
    The codes are written into the entry.
    """

    LOCAL = "x"
    LARGE = "l"
    INLINE = "i"


Values = tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...]
"""For each output location, the (name, tag, text) triples behind its hash."""


class Header(NamedTuple):
    """The part of an entry that lookups and planning read."""

    task: str
    """The task's full path: its Zestfile's absolute path, a colon and its name."""
    key: str
    """The run's cache key in hex."""
    values: Values
    """The keyed values the run had."""
    result: bytes
    """The result digest."""
    size: int
    """The size on disk, in bytes."""
    duration: float
    """How long the run took, in seconds."""
    started: float
    """When the run started, as seconds since the epoch."""
    log: str | None
    """The id of the run's stored log."""
    listings: tuple[str, ...]
    """The digests of the listings its components refer to."""
    directory: bool
    """Whether the entry is a directory, because it has large files."""


class OutFile(NamedTuple):
    """An output of a run."""

    rel: str
    """The path relative to its location; empty for the location itself."""
    kind: FileKind
    """Whether it is a file, a link or a directory."""
    mode: int
    """The permission bits."""
    size: int = 0
    """The size in bytes."""
    digest: bytes | None = None
    """The content digest recorded for it."""
    fingerprint: bytes | None = None
    """The fingerprint digest recorded for it."""
    source: str = ""
    """For a file, where to read it from now."""
    target: str = ""
    """What a link holds."""
    seen: tuple | None = None
    """The `StatKey` the file had when it was hashed."""
    local: bool = False
    """Kept in the output location only: its digest is stored, not its content."""


class OutLocation(NamedTuple):
    """The outputs of one output location."""

    path: str
    """The location's absolute path."""
    files: tuple[OutFile, ...]


class NewEntry(NamedTuple):
    """What a run hands over to be stored."""

    task: str
    """The task's full path: its Zestfile's absolute path, a colon and its name."""
    task_id: str
    """The task's id."""
    key: str
    """The run's cache key in hex."""
    values: Values
    """The keyed values the run had."""
    result: bytes
    """The result digest."""
    duration: float
    """How long the run took, in seconds."""
    started: float
    """When the run started, as seconds since the epoch."""
    log: str | None
    """The id of the run's stored log."""
    listings: tuple[str, ...]
    """The digests of the listings its components refer to."""
    value: bytes | None
    """The pickled return value; None when the task returned nothing to store."""
    paths: tuple[str, ...]
    """The paths the result contains."""
    components: Mapping[str, bytes]
    """The key component map."""
    outputs: Sequence[OutLocation]
    """The outputs, by location."""


class Stored(NamedTuple):
    """The outcome of storing an entry."""

    published: bool
    """Whether this call published the entry; False when an entry was already there."""
    size: int
    """The entry's size on disk, in bytes."""
    replaced: int = 0
    """What the entry that this one replaced was charged, in bytes; 0 when none was replaced or its header can't be
    read."""


class Entry(NamedTuple):
    """An entry read in full."""

    header: Header
    """The entry's header."""
    value: bytes | None
    """The pickled return value."""
    paths: tuple[str, ...]
    """The paths the result contains."""
    components: dict[str, bytes]
    """The key component map."""
    outputs: tuple[tuple[str, tuple[StoredFile, ...]], ...]
    """For each location, its path and its files."""
    path: str
    """Where the entry is stored."""
    data: bytes
    """The inline file data that the files' `inline` offsets point into; empty when it wasn't read."""


class StoredFile(NamedTuple):
    """An output file as an entry records it."""

    rel: str
    """The path relative to its location; empty for the location itself."""
    kind: FileKind
    """Whether it is a file, a link or a directory."""
    mode: int
    """The permission bits."""
    size: int
    """The size in bytes."""
    digest: bytes | None
    """The content digest."""
    fingerprint: bytes | None
    """The fingerprint digest."""
    target: str
    """What a link holds."""
    inline: tuple[int, int] | None
    """Offset and length in the entry's data."""
    large: int | None
    """Number of the file in `large/`."""
    local: bool = False
    """Kept in the output location only; `digest` says what it has to hold."""


class SourceChanged(OSError):
    """An output file changed between being hashed and being stored.

    Attributes:
        path: The file.
    """

    def __init__(self, path: str) -> None:
        """Record the file that changed.

        Args:
            path: The file.
        """
        super().__init__(f"`{path}` changed after it was hashed")
        self.path = path


class EntryGone(Exception):
    """An entry disappeared while it was being read, because another invocation evicted it."""


def entry_id(task_id: str, key: str) -> str:
    """Name an entry for a manifest or a history record.

    Args:
        task_id: The task's id.
        key: The run's cache key in hex.

    Returns:
        `<task_id>/<key>`.
    """
    return f"{task_id}/{key}"


def entry_path(layout: Layout, task_id: str, key: str) -> str:
    """Find where the entry for a key is stored.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The run's cache key in hex.

    Returns:
        The path of the entry under `cache/`.
    """
    return layout.sub("cache", task_id, key)


def charged(size: int) -> int:
    """Round a size up to whole blocks, which is what an entry or a stored log is charged.

    Args:
        size: The size in bytes.

    Returns:
        `size` rounded up to a multiple of `BLOCK`.
    """
    return -(-size // BLOCK) * BLOCK


def _hex(value: bytes | None) -> str | None:
    """Write bytes as hex, keeping None.

    Args:
        value: The bytes, or None.

    Returns:
        The hex text, or None when `value` is None.
    """
    return None if value is None else value.hex()


def _unhex(value: str | None) -> bytes | None:
    """Read bytes from hex, keeping None.

    Args:
        value: The hex text, or None.

    Returns:
        The bytes, or None when `value` is None.
    """
    return None if value is None else bytes.fromhex(value)


# storing ---------------------------------------------------------------------------------------------------


def store(layout: Layout, new: NewEntry, replace: bool = False) -> Stored:
    """Write the entry under `tmp/` and publish it at `cache/<task>/<key>`.

    Where the name exists, the new entry is discarded and `published` is False, unless `replace`: then the
    existing entry is replaced. A file is replaced by a rename; a directory, or an entry that changes between a
    file and a directory, is moved to `trash/` first.

    Args:
        layout: The project's `.zest/`.
        new: What to store.
        replace: Replace an entry that already has the name.

    Returns:
        Whether the entry was published, its size on disk, and what the entry it replaced was charged.

    Raises:
        SourceChanged: an output file isn't the one that was hashed.
        OSError: the entry can't be written, or an output file can't be read.
    """
    inline = bytearray()
    larges: list[str] = []
    out_index = []
    for location in new.outputs:
        files = []
        for f in location.files:
            where: list | None = None
            if f.kind == FileKind.FILE and f.local:
                _check_seen(f, os.stat(f.source))
                where = [Storage.LOCAL]
            elif f.kind == FileKind.FILE and f.size >= LARGE:
                where = [Storage.LARGE, len(larges)]
                larges.append(f.source)
            elif f.kind == FileKind.FILE:
                with open(f.source, "rb") as src:
                    _check_seen(f, os.fstat(src.fileno()))
                    data = src.read()
                where = [Storage.INLINE, len(inline), len(data)]
                inline += data
            files.append([f.rel, f.kind, f.mode, f.size, _hex(f.digest), _hex(f.fingerprint), f.target, where])
        out_index.append({"path": location.path, "files": files})
    meta = json.dumps(
        {
            "paths": list(new.paths),
            "components": {n: v.hex() for n, v in new.components.items()},
            "outputs": out_index,
        }
    ).encode()
    value = new.value if new.value is not None else b""
    sections = {
        "value": [0, len(value)],
        "meta": [len(value), len(meta)],
        "data": [len(value) + len(meta), len(inline)],
    }
    body = value + meta + bytes(inline)
    directory = bool(larges)
    header = {
        "task": new.task,
        "key": new.key,
        "values": [[loc, [list(v) for v in vals]] for loc, vals in new.values],
        "result": new.result.hex(),
        "duration": new.duration,
        "started": new.started,
        "log": new.log,
        "listings": list(new.listings),
        "directory": directory,
        "has_value": new.value is not None,
        "sections": sections,
        "size": 0,
    }
    large_size = sum(charged(os.stat(p).st_size) for p in larges)
    while True:
        header_bytes = json.dumps(header).encode()
        blob = PREFIX.pack(MAGIC, VERSION, len(header_bytes)) + header_bytes + body
        size = charged(len(blob)) + large_size
        if size == header["size"]:
            break
        header["size"] = size

    final = entry_path(layout, new.task_id, new.key)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    os.makedirs(layout.tmp, exist_ok=True)
    old = read_header(layout, new.task_id, new.key) if replace else None
    scratch = os.path.join(layout.tmp, f"entry-{uuid.uuid4().hex}")
    try:
        if directory:
            os.makedirs(os.path.join(scratch, "large"))
            _write_file(os.path.join(scratch, "entry"), blob)
            for n, source in enumerate(larges):
                adapter.clone_file(source, os.path.join(scratch, "large", str(n)))
            for f in (f for location in new.outputs for f in location.files):
                if f.kind == FileKind.FILE and f.size >= LARGE:
                    _check_seen(f, os.stat(f.source))
            published = _publish(layout, scratch, final, True, replace)
        else:
            _write_file(scratch, blob)
            published = _publish(layout, scratch, final, False, replace)
    finally:
        _discard(scratch)
    return Stored(published, header["size"], old.size if old is not None and published else 0)


def _check_seen(f: OutFile, info: os.stat_result) -> None:
    """Check that an output file is still the one that was hashed.

    Args:
        f: The output.
        info: The stat of the file now.

    Raises:
        SourceChanged: The stat differs from the one recorded when the file was hashed.
    """
    if f.seen is not None and stat_key(info) != tuple(f.seen):
        raise SourceChanged(f.source)


def _write_file(path: str, data: bytes) -> None:
    """Create a file that must not exist and write all of the data to it.

    Args:
        path: The file.
        data: Its content.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def _publish(layout: Layout, scratch: str, final: str, directory: bool, replace: bool) -> bool:
    """Move a stored entry from `tmp/` to its name.

    Args:
        layout: The project's `.zest/`.
        scratch: The entry as written under `tmp/`.
        final: The entry's name.
        directory: Whether the entry is a directory.
        replace: Replace an entry that already has the name.

    Returns:
        Whether the entry was published.
    """
    exists = os.path.lexists(final)
    if exists and not replace:
        return False
    if exists:
        if not directory and os.path.isfile(final):
            os.replace(scratch, final)
            return True
        try:
            atomic.move_to_trash(layout.trash, final)
        except FileNotFoundError:
            pass  # another writer replacing the same entry moved it first
    if directory:
        return atomic.publish_dir(scratch, final)
    return atomic.publish_link(scratch, final)


def _discard(path: str) -> None:
    """Remove what is left of an entry under `tmp/`.

    Args:
        path: The entry as written under `tmp/`, which may be gone.
    """
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


# reading ---------------------------------------------------------------------------------------------------


def _open(path: str) -> BinaryIO | None:
    """Open the entry file at a path, which is the entry itself or `entry` inside a directory entry.

    Args:
        path: The entry's path.

    Returns:
        The file opened for reading in binary mode, or None when there is no entry at `path`.
    """
    try:
        return open(path, "rb")
    except IsADirectoryError:
        return records.open_record(os.path.join(path, "entry"))
    except FileNotFoundError, NotADirectoryError:
        return None


def _read_header(f: BinaryIO) -> tuple[Header, dict] | None:
    """Read the header at the start of an open entry.

    Args:
        f: The open entry, at its start.

    Returns:
        The parsed header and the header's raw object, or None when the entry isn't of this format.

    Raises:
        KeyError: The header lacks a field that entries of this format have.
        TypeError: A field has the wrong type.
    """
    raw = records.read_framed(f, PREFIX, MAGIC, VERSION)
    if raw is None:
        return None
    header = Header(
        raw["task"],
        raw["key"],
        tuple((loc, tuple(tuple(v) for v in vals)) for loc, vals in raw["values"]),
        bytes.fromhex(raw["result"]),
        raw["size"],
        raw["duration"],
        raw["started"],
        raw["log"],
        tuple(raw["listings"]),
        raw["directory"],
    )
    return header, raw


def read_header(layout: Layout, task_id: str, key: str) -> Header | None:
    """Read the header of the entry for a key.

    Only the header is read, so the cost doesn't grow with the size of the outputs.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The run's cache key in hex.

    Returns:
        The header; None when there is no entry, or its bytes don't parse or are of another format.
    """
    f = _open(entry_path(layout, task_id, key))
    if f is None:
        return None
    with f:
        found = _read_header(f)
    return None if found is None else found[0]


def read(layout: Layout, task_id: str, key: str, with_data: bool = True) -> Entry | None:
    """Read the whole entry for a key.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The run's cache key in hex.
        with_data: Read the inline file data. Without it `Entry.data` is empty, which is enough for a run that
            is up to date.

    Returns:
        The entry; None when there is none, or its bytes don't parse or are of another format.
    """
    path = entry_path(layout, task_id, key)
    f = _open(path)
    if f is None:
        return None
    with f:
        found = _read_header(f)
        if found is None:
            return None
        header, raw = found
        sections = raw["sections"]
        base = f.tell()
        f.seek(base + sections["value"][0])
        value = f.read(sections["value"][1]) if raw["has_value"] else None
        f.seek(base + sections["meta"][0])
        meta = records.parse_json(f.read(sections["meta"][1]))
        f.seek(base + sections["data"][0])
        data = f.read(sections["data"][1]) if with_data else b""
    if meta is None:
        return None
    outputs = []
    for loc in meta["outputs"]:
        files = []
        for rel, kind, mode, size, digest, fp, target, where in loc["files"]:
            inline = (where[1], where[2]) if where and where[0] == Storage.INLINE else None
            large = where[1] if where and where[0] == Storage.LARGE else None
            local = bool(where) and where[0] == Storage.LOCAL
            files.append(
                StoredFile(rel, FileKind(kind), mode, size, _unhex(digest), _unhex(fp), target, inline, large, local)
            )
        outputs.append((loc["path"], tuple(files)))
    components = {n: bytes.fromhex(v) for n, v in meta["components"].items()}
    return Entry(header, value, tuple(meta["paths"]), components, tuple(outputs), path, data)


def is_local(rel: str, patterns: Sequence[str]) -> bool:
    """Say whether a file matches one of the patterns of `@cached(local=...)`.

    A pattern is a `/`-separated list of components. In a component `*` matches any run of characters except
    `/`, `?` one character and `[...]` a set; a component `**` matches any number of directories, including
    none. A pattern ending in `**` matches every file below its directory.

    Args:
        rel: The file's path relative to the output directory.
        patterns: The patterns.

    Returns:
        True when `rel` matches at least one pattern.
    """
    parts = rel.split("/")
    return any(_match_parts(pattern.strip("/").split("/"), parts) for pattern in patterns)


def _match_parts(pattern: list[str], parts: list[str]) -> bool:
    """Match the components of a path against the components of a pattern.

    Args:
        pattern: The pattern's components.
        parts: The path's components.

    Returns:
        True when the pattern matches all of the path.
    """
    if not pattern:
        return not parts
    head = pattern[0]
    if head == "**":
        if len(pattern) == 1:
            return bool(parts)
        return any(_match_parts(pattern[1:], parts[i:]) for i in range(len(parts) + 1))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], head) and _match_parts(pattern[1:], parts[1:])


def local_files(entry: Entry) -> list[tuple[str, StoredFile]]:
    """List the files of an entry that are kept in their output location only.

    Args:
        entry: The entry.

    Returns:
        (absolute path, file) for each such file.
    """
    found = []
    for location, files in entry.outputs:
        for f in files:
            if f.local:
                found.append((os.path.join(location, f.rel) if f.rel else location, f))
    return found


def large_path(entry: Entry, number: int) -> str:
    """Say where a large file of a directory entry is kept.

    Args:
        entry: The directory entry.
        number: The file's number in `large/`.

    Returns:
        The path of the large file.
    """
    return os.path.join(entry.path, "large", str(number))


def unchanged(entry: Entry) -> bool:
    """Say whether the entry at `entry.path` still has the header `entry` was read with.

    Files taken from its `large/` directory then belong to the entry that was read and not to one that
    replaced it.

    Args:
        entry: The entry as it was read.

    Returns:
        True when the entry still has that header. False when the entry is gone, or isn't of this format.
    """
    f = _open(entry.path)
    if f is None:
        return False
    with f:
        found = _read_header(f)
    return found is not None and found[0] == entry.header


def touch(layout: Layout, task_id: str, key: str) -> None:
    """Record a use of an entry: its modification time is its last use.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        key: The run's cache key in hex.
    """
    now = time.time()
    try:
        os.utime(entry_path(layout, task_id, key), (now, now))
    except OSError:
        pass  # the time only steers eviction, so an entry that is gone or a `.zest/` that can't be written costs nothing


class Listed(NamedTuple):
    """An entry found by walking `cache/`."""

    task_id: str
    """The task's id."""
    key: str
    """The run's cache key in hex."""
    path: str
    """Where the entry is stored."""
    header: Header
    """The entry's header."""
    used: float
    """When the entry was last used, as seconds since the epoch: its modification time."""


def scan(layout: Layout) -> Iterator[Listed]:
    """Walk every entry in the cache, reading each header.

    This costs a read for every entry, so only eviction, `--cache --clear` and the tidy-up do it.

    Args:
        layout: The project's `.zest/`.

    Yields:
        Each entry that has a header of this format. An entry that is removed while the walk is under way, or isn't
        of this format, is left out.
    """
    try:
        tasks = os.listdir(layout.sub("cache"))
    except FileNotFoundError:
        return
    for task_id in tasks:
        try:
            keys = os.listdir(layout.sub("cache", task_id))
        except FileNotFoundError, NotADirectoryError:
            continue
        for key in keys:
            header = read_header(layout, task_id, key)
            if header is None:
                continue
            try:
                used = os.stat(entry_path(layout, task_id, key)).st_mtime
            except FileNotFoundError:
                continue
            yield Listed(task_id, key, entry_path(layout, task_id, key), header, used)
