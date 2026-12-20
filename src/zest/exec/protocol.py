"""Work items, result envelopes, the plain header and pipe framing (wiki Architecture §7)."""

import os
import struct
from enum import IntEnum
from typing import BinaryIO, NamedTuple

from zest._version import __version__
from zest.core.ir import Locator, RunId
from zest.state.entries import Entry

PROTOCOL = 1
MARKER = b"ZEST"


class Status(IntEnum):
    """How a run ended, as `ResultEnvelope.status` reports it."""

    OK = 0
    FAILED = 1
    CANCELLED = 2
    NOT_STORED = 3


# The words that mark a run's warning about `local=` patterns that match nothing; the invoker shows it once per task.
UNMATCHED_LOCAL = "` has `local=` pattern"


class HeaderError(Exception):
    """The header a worker or job was given isn't the one it expects."""


def header_line(root: str) -> bytes:
    """The plain-text first line of a pipe or spec: read before anything is unpickled."""
    return b"\t".join([MARKER, str(PROTOCOL).encode(), __version__.encode(), os.fsencode(root)]) + b"\n"


def check_header(line: bytes, root: str) -> None:
    """Checks that the first line of a work stream is a Zest header for this protocol, version and project.

    Args:
        line: The first line read from the stream, including its newline.
        root: The project root this worker or job serves.

    Raises:
        HeaderError: The line isn't a Zest header, or comes from another protocol, version or project root.
    """
    parts = line.rstrip(b"\n").split(b"\t")
    if len(parts) != 4 or parts[0] != MARKER:
        raise HeaderError("this isn't a Zest work stream")
    sent_protocol = parts[1].decode(errors="replace")
    sent_version = parts[2].decode(errors="replace")
    sent_root = os.fsdecode(parts[3])
    if sent_protocol != str(PROTOCOL) or sent_version != __version__:
        raise HeaderError(
            f"protocol {sent_protocol} / Zest {sent_version} sent to protocol {PROTOCOL} / Zest {__version__}"
        )
    if sent_root != root:
        raise HeaderError(f"work for {sent_root} sent to a worker for {root}")


class Snapshot(NamedTuple):
    """A Zestfile's recorded source: its module name, path and digest."""

    module: str
    path: str
    digest: str


class TaskRef(NamedTuple):
    """The task a work item runs: its name as shown to the user, how a worker finds it, and the sources it came from."""

    full_path: str
    locator: Locator
    snapshots: tuple
    """The Zestfile and the files it includes."""


class WorkItem(NamedTuple):
    """One run.

    `values` are `(name, pickled value, None)` for a converted value, or `(name, None, (text, base, pickled
    fixed values))` for a value that couldn't be pickled and is converted again by the worker, with the values
    its `needs` link fixed. `inputs` is a pickled dict from a parameter to the result of its dependency, or to
    the results of a fan-out (see `Runtime`). `args` are the pickled pass-through arguments, `outs` the `(name,
    absolute path)` of each output directory and `scratch` the names of the `Scratch` parameters. `creates` are
    the `(template, absolute path)` of each `@creates`. `keyed` is `(location, ((name, tag, text), ...))` for
    each output location: the values behind its hash. `scratch_dir` is where `Scratch` directories go, None for
    the temp directory.

    The rest is what the run needs to store its result. `cached` says the run stores an entry when it succeeds, and
    `replace` that it replaces one that exists (`--rerun`). `key` is the hex of the cache key and `components` its
    component map as (name, bytes) pairs; both are empty for a run that has no key. `assignment` is the name history
    keeps the run under, `values_text` its keyed values as (name, text) pairs, and `listings` the digests of the large
    components. `fingerprint` says the task has a fingerprint function. `watch_files` holds `(path, stat)` of each
    input file the run was given (the stat is None for one that doesn't exist), `watch_dirs` `(path, listing)` of each directory, with a listing being
    `((relative name, stat), ...)`, and `watch_locations` `(location, manifest identity)` of each location a direct
    dependency wrote; `skip` lists the paths left out of those checks, which the run writes itself. `snapshots`
    are the digests of the Zestfile sources the run executes. `claims` lists what the run holds claims on, and `local` the
    `@cached(local=...)` patterns of files in its output directories that the entry records by digest and doesn't store.
    """

    invocation: str
    run: str
    task: TaskRef
    log: str
    """Absolute path of the run's live log."""
    interactive: bool = False
    values: tuple = ()
    args: tuple = ()
    outs: tuple = ()
    inputs: bytes = b""
    scratch: tuple = ()
    creates: tuple = ()
    keyed: tuple = ()
    scratch_dir: str | None = None
    cached: bool = False
    replace: bool = False
    key: str = ""
    components: tuple = ()
    assignment: str = ""
    values_text: tuple = ()
    listings: tuple = ()
    fingerprint: bool = False
    watch_files: tuple = ()
    watch_dirs: tuple = ()
    watch_locations: tuple = ()
    skip: tuple = ()
    snapshots: tuple = ()
    claims: tuple = ()
    local: tuple = ()


class ErrorInfo(NamedTuple):
    """What a failed run reports: the kind of failure, its message and traceback, and notes to show after it."""

    type: str
    """The name of the exception's type, or of the kind of failure Zest detected."""
    message: str
    """The text shown for the failure."""
    traceback: str
    """Empty when only the message is to be shown."""
    task_failed: bool
    """False when the task's code raised an exception. True for a failure that Zest reports itself, such as a
    missing `@creates` file or a worker that died."""
    notes: tuple[str, ...] = ()
    """Lines shown after the failure, such as where a `Scratch` directory was kept."""


class ResultEnvelope(NamedTuple):
    """What a run reports.

    `result_digest` is what its dependants' keys see, `paths` the `Path`s in its return value, `outputs` the
    file-index records the run made, by path, and `stored` whether its entry was stored (`entry` names it,
    `size` is what it is charged). `restored` is set on the envelope the invoker makes for a run it found up to
    date or restored.
    """

    run: str
    status: Status
    value: bytes | None = None
    """The pickled return value."""
    result_digest: bytes | None = None
    paths: tuple = ()
    outputs: dict | None = None
    stored: bool = False
    entry: str | None = None
    size: int = 0
    restored: bool = False
    error: ErrorInfo | None = None
    warnings: tuple = ()
    started: float = 0.0
    duration: float = 0.0


def cached_envelope(run_id: RunId, entry: Entry, name: str) -> ResultEnvelope:
    """The envelope of a run whose result came from the cache instead of from a worker.

    Args:
        run_id: The run the entry belongs to.
        entry: The cache entry, which holds the run's result and when it ran.
        name: The entry's name, as `state.entries.entry_id` gives it.

    Returns:
        An OK envelope that has `restored` set, which is how the invoker shows a run that was found up to
        date or restored.
    """
    return ResultEnvelope(
        run=run_id,
        status=Status.OK,
        value=entry.value,
        result_digest=entry.header.result,
        paths=entry.paths,
        restored=True,
        entry=name,
        started=entry.header.started,
        duration=entry.header.duration,
    )


_LENGTH = struct.Struct(">Q")


def encode_frame(payload: bytes) -> bytes:
    """Wraps `payload` in a frame: its length as eight bytes, then the payload.

    Args:
        payload: The bytes to send.

    Returns:
        The bytes to write to the pipe.
    """
    return _LENGTH.pack(len(payload)) + payload


def read_frame(fp: BinaryIO) -> bytes | None:
    """The next frame from a blocking binary file, or None at end of file."""
    head = fp.read(_LENGTH.size)
    if len(head) < _LENGTH.size:
        return None
    (length,) = _LENGTH.unpack(head)
    body = fp.read(length)
    if len(body) < length:
        return None
    return body


class FrameBuffer:
    """Collects bytes read from a pipe and hands out complete frames."""

    def __init__(self) -> None:
        """Starts with no bytes buffered."""
        self._data = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        """Adds bytes read from the pipe and returns the frames that are now complete.

        Args:
            data: The bytes just read. A frame may be split across calls.

        Returns:
            The payload of each complete frame, in order. A partial frame stays buffered.
        """
        self._data += data
        frames = []
        while len(self._data) >= _LENGTH.size:
            (length,) = _LENGTH.unpack_from(self._data)
            end = _LENGTH.size + length
            if len(self._data) < end:
                break
            frames.append(bytes(self._data[_LENGTH.size : end]))
            del self._data[:end]
        return frames
