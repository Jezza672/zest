"""The log record format, writing, and the stored form of finished logs (R11, wiki Architecture §6).

A log is a sequence of framed records, so output that isn't for display (`sh(quiet=True)`) and warnings
can be told apart from the rest. A record is a 13-byte header (kind, time, length) and the data. A live log
is the file a run writes; a finished log is compressed with zstd and kept once in `.zest/logs/`, and the
run's entry and history record refer to it by id.
"""

import os
import struct
import threading
import time
from enum import Enum
from typing import NamedTuple

from zest.state import atomic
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
    kind: bytes
    time: float
    data: bytes

    @property
    def quiet(self) -> bool:
        return self.kind in (LogKind.QUIET_STDOUT, LogKind.QUIET_STDERR)


class LogWriter:
    """Appends records to a log file. A record is written under a lock, so records don't interleave."""

    def __init__(self, path: str):
        self.path = path
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self._lock = threading.Lock()

    def write(self, kind: LogKind, data: bytes) -> None:
        if not data:
            return
        record = HEADER.pack(kind, time.time(), len(data)) + data
        with self._lock:
            view = memoryview(record)
            while view:
                view = view[os.write(self._fd, view) :]

    def close(self) -> None:
        with self._lock:
            if self._fd >= 0:
                os.close(self._fd)
                self._fd = -1


def parse(buffer: bytes) -> tuple[list[LogRecord], int]:
    """The complete records at the start of `buffer`, and how many bytes they took.

    A record that has only partly arrived is left for the next call.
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
    with open(path, "rb") as f:
        return parse(f.read())[0]


def stored_path(layout: Layout, log_id: str) -> str:
    """Where the finished log `log_id` is kept."""
    return layout.sub("logs", log_id)


def store(layout: Layout, live_path: str, log_id: str) -> bool:
    """Compress the live log at `live_path` into `.zest/logs/<log_id>`.

    An empty log is stored too, because a run that printed nothing has a log. Returns False, and stores
    nothing, when the live log is missing.
    """
    from compression import zstd

    try:
        with open(live_path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return False
    os.makedirs(layout.sub("logs"), exist_ok=True)
    atomic.write_atomic(stored_path(layout, log_id), zstd.compress(data))
    return True


def read_stored(layout: Layout, log_id: str) -> list[LogRecord] | None:
    """The records of the finished log `log_id`, or None when it isn't stored."""
    from compression import zstd

    try:
        with open(stored_path(layout, log_id), "rb") as f:
            data = zstd.decompress(f.read())
    except FileNotFoundError, zstd.ZstdError:
        return None
    return parse(data)[0]
