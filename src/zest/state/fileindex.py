"""The file index: a memo from a file's stat to its content digest (wiki Architecture §6, J33, J24).

Like git's index, it maps a path's size, modification and change times, inode and device to the sha256 of
its content, and a file whose stat matches isn't read again. A file that was modified within the timestamp
granularity of when it was hashed is hashed again next time, judged by a timestamp from the filesystem that
holds `.zest/` when the file is on it, and by the local clock with a margin otherwise. For a file written by a
task with a fingerprint function the record also holds the fingerprint digest, which keys use instead of the
raw one.

The index is only a memo, so concurrent writers merge by write-and-rename and a lost update costs a rehash.
Threads of one process share an index; a lock guards its tables, and it isn't held while a file is read.
"""

import os
import pickle
import threading
import time
from collections.abc import Callable, Mapping
from typing import NamedTuple

from zest.state import atomic, hashing
from zest.state.hashing import StatKey
from zest.state.layout import Layout

FORMAT = 1
GRANULARITY_NS = 2_000_000_000  # the coarsest timestamp resolution relied on
MARGIN_NS = 3_000_000_000  # added when the file is on a different filesystem from `.zest/`
PROBE_REFRESH = 0.25  # seconds a probe timestamp is reused


class Record(NamedTuple):
    """What the index knows about a file: its stat when it was hashed, the timestamp of the hashing (the
    `stamp`), its content digest and, for a file a fingerprint function covers, the fingerprint digest."""

    stat: StatKey
    stamp: int
    digest: bytes
    fingerprint: bytes | None = None


def trusted(record: Record, info: StatKey) -> bool:
    """Whether `record` still describes a file whose stat is `info`.

    The stat has to match, and so must the file's timestamps be older than the stamp by more than the
    granularity, so that a rewrite in the same tick as the hashing is noticed. A record with a fingerprint
    digest is held to the same test.
    """
    return record.stat == info and _settled(record, info)


def _settled(record: Record, info: StatKey) -> bool:
    return max(info[1], info[2]) + GRANULARITY_NS < record.stamp


class FileIndex:
    """The memo of one process. `load` and `save` read and write `.zest/state/files`."""

    def __init__(self, layout: Layout, clock: Callable[[], int] | None = None) -> None:
        self.layout = layout
        self._records: dict[str, Record] = {}
        self._dirty: set[str] = set()
        self._loaded = False
        self._lock = threading.RLock()
        self._clock = clock
        self._probe_at = 0.0
        self._probe_ns = 0
        self._zest_dev: int | None = None
        self.hashed = 0  # files read, for tests

    @property
    def path(self) -> str:
        return self.layout.sub("state", "files")

    # persistence -----------------------------------------------------------------------------------------

    def _read_disk(self) -> dict[str, Record]:
        try:
            with open(self.path, "rb") as f:
                raw = pickle.load(f)
            if raw.get("format") != FORMAT:
                return {}
            return {p: Record(*r) for p, r in raw["files"].items()}
        except OSError, EOFError, pickle.UnpicklingError, AttributeError, KeyError, TypeError, ValueError:
            return {}

    def load(self) -> None:
        """Read the index from disk, once. Records made in this process before then are kept."""
        with self._lock:
            if self._loaded:
                return
            disk = self._read_disk()
            disk.update(self._records)
            self._records = disk
            self._loaded = True

    def save(self) -> None:
        """Merge what this process recorded into the file on disk, by write-and-rename."""
        with self._lock:
            if not self._dirty:
                return
            dirty = set(self._dirty)
            merged = self._read_disk()
            for path in dirty:
                merged[path] = self._records[path]
            raw = {"format": FORMAT, "files": {p: tuple(r) for p, r in merged.items()}}
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            atomic.write_atomic(self.path, pickle.dumps(raw, protocol=pickle.HIGHEST_PROTOCOL))
            self._dirty -= dirty

    # timestamps ------------------------------------------------------------------------------------------

    def _stamp(self, info: StatKey) -> int:
        """The time to record for a file hashed now: a timestamp from the filesystem that holds `.zest/` (the
        modification time of a probe file there) when the file is on that filesystem, else the local clock minus
        a margin."""
        if self._clock is not None:
            return self._clock()
        if self._zest_dev is None:
            try:
                self._zest_dev = os.stat(self.layout.zest).st_dev
            except OSError:
                self._zest_dev = -1
        if info[4] != self._zest_dev:
            return time.time_ns() - MARGIN_NS
        now = time.monotonic()
        if now - self._probe_at > PROBE_REFRESH:
            probe = self.layout.sub("state", "stamp")
            try:
                os.utime(probe, None)
            except FileNotFoundError:
                os.makedirs(os.path.dirname(probe), exist_ok=True)
                with open(probe, "ab"):
                    pass
                os.utime(probe, None)
            self._probe_ns = os.stat(probe).st_mtime_ns
            self._probe_at = now
        return self._probe_ns

    # lookups ---------------------------------------------------------------------------------------------

    def lookup(self, path: str, info: StatKey) -> Record | None:
        """The record for `path` if it describes a file with stat `info`."""
        self.load()
        with self._lock:
            record = self._records.get(path)
        if record is not None and trusted(record, info):
            return record
        return None

    def raw_digest(self, path: str, info: os.stat_result | StatKey | None = None) -> bytes:
        """The digest of the file's content, read only when the index has no trusted record of it."""
        return self._digest(path, info)[0]

    def digest(self, path: str, info: os.stat_result | StatKey | None = None) -> bytes:
        """The digest keys use for the file: its fingerprint digest when it has one, else its content digest."""
        raw, fingerprint = self._digest(path, info)
        return fingerprint if fingerprint is not None else raw

    def _digest(self, path: str, info: os.stat_result | StatKey | None) -> tuple[bytes, bytes | None]:
        if info is None:
            info = os.stat(path)
        key = hashing.stat_key(info) if isinstance(info, os.stat_result) else info
        record = self.lookup(path, key)
        if record is not None:
            return record.digest, record.fingerprint
        with self._lock:
            old = self._records.get(path)
            stamp = self._stamp(key)
        digest = hashing.digest_file(path)
        with self._lock:
            self.hashed += 1
        # A record that fails only on time keeps its fingerprint when the content is what it was.
        kept = old.fingerprint if old is not None and old.stat == key and old.digest == digest else None
        self.record(path, key, digest, kept, stamp)
        return digest, kept

    def record(
        self, path: str, info: StatKey, digest: bytes, fingerprint: bytes | None = None, stamp: int | None = None
    ) -> None:
        """Remember the digests of a file whose stat is `info`."""
        with self._lock:
            self._records[path] = Record(info, self._stamp(info) if stamp is None else stamp, digest, fingerprint)
            self._dirty.add(path)

    def merge(self, records: Mapping[str, tuple]) -> None:
        """Take the records another process made, as `(stat, stamp, digest, fingerprint)` by path."""
        with self._lock:
            for path, raw in records.items():
                self._records[path] = Record(*raw)
                self._dirty.add(path)

    def export(self, paths: list[str]) -> dict[str, tuple]:
        """The records this process holds for `paths`, to send to another process."""
        with self._lock:
            return {p: tuple(self._records[p]) for p in paths if p in self._records}
