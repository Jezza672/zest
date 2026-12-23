"""The log record format, writing, and the stored form of finished logs (wiki Architecture §6).

A log is a sequence of framed records, so output that isn't for display (`sh(quiet=True)`) and warnings
can be told apart from the rest. A record is a 13-byte header (kind, time, length) and the data. A live log
is the file a run writes; a finished log is compressed with zstd and kept once in `.zest/logs/`, and the
run's entry and history record refer to it by id.
"""

import os
import struct
import threading
import time
from compression import zstd
from enum import Enum
from typing import NamedTuple

from zest.state import atomic, entries
from zest.state.layout import Layout


class LogKind(bytes, Enum):
    """The one-byte tag of a log record, as written to the log file.

    The members are bytes because `struct` packs the tag as one byte.
    """

    STDOUT = b"o"
    STDERR = b"e"
    QUIET_STDOUT = b"q"
    QUIET_STDERR = b"r"
    WARNING = b"w"


HEADER = struct.Struct(">cdI")


class LogRecord(NamedTuple):
    """One record of a log."""

    kind: bytes
    """The record's `LogKind` tag."""
    time: float
    """When the record was written, as seconds since the epoch."""
    data: bytes
    """What was written."""

    @property
    def quiet(self) -> bool:
        """Whether the record is output that isn't for display."""
        return self.kind in (LogKind.QUIET_STDOUT, LogKind.QUIET_STDERR)


class LogWriter:
    """Appends records to a log file. A record is written under a lock, so records don't interleave."""

    def __init__(self, path: str) -> None:
        """Open a log file for appending, creating it when it doesn't exist.

        Args:
            path: The log file.
        """
        self.path = path
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self._lock = threading.Lock()

    def write(self, kind: LogKind, data: bytes) -> None:
        """Append one record. Empty data writes nothing.

        Args:
            kind: The record's kind.
            data: What to record.
        """
        if not data:
            return
        record = HEADER.pack(kind, time.time(), len(data)) + data
        with self._lock:
            view = memoryview(record)
            while view:
                view = view[os.write(self._fd, view) :]

    def close(self) -> None:
        """Close the file. Closing twice is harmless."""
        with self._lock:
            if self._fd >= 0:
                os.close(self._fd)
                self._fd = -1


def parse(buffer: bytes) -> tuple[list[LogRecord], int]:
    """Split a buffer into records.

    A record that has only partly arrived is left for the next call.

    Args:
        buffer: The bytes of a log, or the start of one.

    Returns:
        The complete records at the start of `buffer`, and how many bytes they took.
    """
    records = []
    pos = 0
    size = HEADER.size
    while len(buffer) - pos >= size:
        kind, stamp, length = HEADER.unpack_from(buffer, pos)
        end = pos + size + length
        if end > len(buffer):
            break
        records.append(LogRecord(kind, stamp, bytes(buffer[pos + size : end])))
        pos = end
    return records, pos


def read_all(path: str) -> list[LogRecord]:
    """Read every complete record of a live log.

    Args:
        path: The log file.

    Returns:
        The records, in order. A record that is only partly written at the end of the file is left out.

    Raises:
        OSError: The file can't be read.
    """
    with open(path, "rb") as f:
        return parse(f.read())[0]


def stored_path(layout: Layout, log_id: str) -> str:
    """Find where a finished log is kept.

    Args:
        layout: The project's `.zest/`.
        log_id: The log's id.

    Returns:
        The path under `logs/`.
    """
    return layout.sub("logs", log_id)


def store(layout: Layout, live_path: str, log_id: str) -> bool:
    """Compress a live log into `.zest/logs/<log_id>`.

    An empty log is stored too, because a run that printed nothing has a log.

    Args:
        layout: The project's `.zest/`.
        live_path: The live log file.
        log_id: The id to store it under.

    Returns:
        False, with nothing stored, when the live log is missing; True otherwise.
    """
    try:
        with open(live_path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return False
    os.makedirs(layout.sub("logs"), exist_ok=True)
    atomic.write_atomic(stored_path(layout, log_id), zstd.compress(data))
    return True


def read_stored(layout: Layout, log_id: str) -> list[LogRecord] | None:
    """Read a finished log.

    Args:
        layout: The project's `.zest/`.
        log_id: The log's id.

    Returns:
        The records; None when the log isn't stored or can't be decompressed.
    """
    try:
        with open(stored_path(layout, log_id), "rb") as f:
            data = zstd.decompress(f.read())
    except FileNotFoundError, zstd.ZstdError:
        return None
    return parse(data)[0]


def charged(layout: Layout, log_id: str) -> int | None:
    """Find what a stored log is charged against `cache-size`.

    Args:
        layout: The project's `.zest/`.
        log_id: The log's id.

    Returns:
        The log's size rounded up to whole blocks; None when the log isn't stored.
    """
    try:
        return entries.charged(os.stat(stored_path(layout, log_id)).st_size)
    except FileNotFoundError:
        return None
