"""The log record format and writing (R11).

A log is a sequence of framed records, so output that isn't for display (`sh(quiet=True)`) and warnings
can be told apart from the rest. A record is a 13-byte header (kind, time, length) and the data.
"""

import os
import struct
import threading
import time
from typing import NamedTuple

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
        return self.kind in (QUIET_STDOUT, QUIET_STDERR)


class LogWriter:
    """Appends records to a log file. A record is written under a lock, so records don't interleave."""

    def __init__(self, path: str):
        self.path = path
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self._lock = threading.Lock()

    def write(self, kind: bytes, data: bytes) -> None:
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
