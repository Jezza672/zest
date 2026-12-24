"""Work items, result envelopes, the plain header and pipe framing (wiki Architecture §7)."""

import os
import pickle
import struct
from collections.abc import Sequence
from enum import IntEnum
from typing import BinaryIO, NamedTuple

from zest._version import __version__
from zest.core.ir import Locator, RunId
from zest.state import atomic
from zest.state.claims import ClaimRef
from zest.state.entries import Entry

PROTOCOL = 1
MARKER = b"ZEST"


class Status(IntEnum):
    """How a run ended, as `ResultEnvelope.status` reports it."""

    OK = 0
    FAILED = 1
    CANCELLED = 2
    """The run stopped because its claims were taken over, or a holder it took over from may have written. Nothing
    was stored, and the run is decided again."""
    NOT_STORED = 3


SPEC_SUFFIX = ".spec"
"""The ending of the name of a spec file, which holds the work items of a farm job."""

RESULT_SUFFIX = ".result"
"""The ending of the name of a result file, which a farm job writes next to its spec."""

CANCEL_MARKER = "cancel"
"""The name of the file in an invocation's run directory that tells its farm jobs to stop."""

# The words that mark a run's warning about `local=` patterns that match nothing; the invoker shows it once per task.
UNMATCHED_LOCAL = "` has `local=` pattern"


class HeaderError(Exception):
    """The header a worker or job was given isn't the one it expects."""


def header_line(root: str) -> bytes:
    """Build the plain-text first line of a pipe or spec.

    It is read before anything is unpickled, so a worker can refuse work from another protocol, version or project.

    Args:
        root: The project root.

    Returns:
        The marker, protocol number, Zest version and root, separated by tabs, with a newline.
    """
    return b"\t".join([MARKER, str(PROTOCOL).encode(), __version__.encode(), os.fsencode(root)]) + b"\n"


def check_header(line: bytes, root: str) -> None:
    """Check that the first line of a work stream is a Zest header for this protocol, version and project.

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
    """A Zestfile's recorded source."""

    module: str
    """The Zestfile's module name."""
    path: str
    """The Zestfile's path."""
    digest: str
    """The digest of the source, which names the stored copy."""


class TaskRef(NamedTuple):
    """The task a work item runs, and the sources a worker needs to find it."""

    full_path: str
    """The task's name as shown to the user."""
    locator: Locator
    """Where the task is defined, which is how a worker finds it."""
    snapshots: tuple
    """The Zestfile and the files it includes."""


class WorkItem(NamedTuple):
    """One run, as sent to a worker.

    The fields up to `scratch_dir` are what the worker needs to call the task. The fields from `cached` on are what
    it needs to store the run's result and to check what the run read.
    """

    invocation: str
    """The id of the invocation the run belongs to."""
    run: str
    """The run's id."""
    task: TaskRef
    """The task to run."""
    log: str
    """Absolute path of the run's live log."""
    interactive: bool = False
    """Whether the run is interactive."""
    values: tuple = ()
    """The task's parameter values.

    Each is `(name, pickled value, None)` for a converted value. A value that couldn't be pickled is
    `(name, None, (text, base, pickled fixed values))`: the worker converts the text again, with the values its
    `needs` link fixed.
    """
    args: tuple = ()
    """The pickled pass-through arguments."""
    outs: tuple = ()
    """The `(name, absolute path)` of each output directory."""
    inputs: bytes = b""
    """A pickled dict from a parameter to the result of its dependency, or to the results of a fan-out.

    A single result is `("one", result)` and a fan-out is `("many", fields, ((point, result), ...))`. A result
    is None when the dependency returned nothing that was kept.
    """
    scratch: tuple = ()
    """The names of the `Scratch` parameters."""
    creates: tuple = ()
    """The `(template, absolute path)` of each `@creates`."""
    keyed: tuple = ()
    """`(location, ((name, tag, text), ...))` for each output location: the values behind its hash."""
    scratch_dir: str | None = None
    """The directory where `Scratch` directories go; None for the temp directory."""
    cached: bool = False
    """Whether the run stores an entry when it succeeds."""
    replace: bool = False
    """Whether the run replaces an entry that exists (`--rerun`)."""
    key: str = ""
    """The hex of the cache key; empty for a run that has no key."""
    components: tuple = ()
    """The key's component map as `(name, bytes)` pairs; empty for a run that has no key."""
    assignment: str = ""
    """The name history keeps the run under."""
    values_text: tuple = ()
    """The keyed values as `(name, text)` pairs."""
    listings: tuple = ()
    """The digests of the large components."""
    fingerprint: bool = False
    """Whether the task has a fingerprint function."""
    watch_files: tuple = ()
    """The `(path, stat)` of each input file the run was given; the stat is None for one that doesn't exist."""
    watch_dirs: tuple = ()
    """The `(path, listing)` of each input directory, where a listing is `((relative name, stat), ...)`."""
    watch_locations: tuple = ()
    """The `(location, manifest identity)` of each location a direct dependency wrote."""
    skip: tuple = ()
    """The paths left out of the checks on `watch_files`, `watch_dirs` and `watch_locations`, which the run writes."""
    snapshots: tuple = ()
    """The digests of the Zestfile sources the run executes."""
    claims: tuple[ClaimRef, ...] = ()
    """The claims the run holds; the job makes them its own, keeps them alive and releases them."""
    local: tuple = ()
    """The `@cached(local=...)` patterns of files in its output directories.

    The entry records those files by digest and doesn't store them.
    """
    output_dir: str = "zest-out"
    """The `output-dir` setting, resolved by the invoker, which a static source uses to skip output directories."""
    modifies: tuple[str, ...] = ()
    """The `@modifies` patterns of the task, relative to `modifies_base`; empty for a task without any."""
    modifies_base: str = ""
    """The directory that relative `@modifies` patterns are resolved against: the task's Zestfile's directory."""


class ErrorInfo(NamedTuple):
    """What a failed run reports: the kind of failure, its message and traceback, and notes to show after it."""

    type: str
    """The name of the exception's type, or of the kind of failure Zest detected."""
    message: str
    """The text shown for the failure."""
    traceback: str
    """The traceback to show; empty when only the message is to be shown."""
    task_failed: bool
    """Whether the failure is shown by its message alone.

    True when the task raised `TaskFailed`, or Zest found the failure itself, such as a missing `@creates` file, a
    pickling error or a worker that died. False when the task raised any other exception, whose traceback is shown.
    """
    notes: tuple[str, ...] = ()
    """Lines shown after the failure, such as where a `Scratch` directory was kept."""


class ResultEnvelope(NamedTuple):
    """What a run reports."""

    run: str
    """The run's id."""
    status: Status
    """How the run ended."""
    value: bytes | None = None
    """The pickled return value."""
    result_digest: bytes | None = None
    """What the keys of the run's dependants see of its result."""
    paths: tuple = ()
    """The `Path`s in the return value."""
    outputs: dict | None = None
    """The file-index records the run made, by path."""
    stored: bool = False
    """Whether the run's entry was stored."""
    entry: str | None = None
    """The name of the stored entry."""
    size: int = 0
    """What the stored entry is charged, in bytes."""
    replaced: int = 0
    """What the entry that the stored one replaced was charged, in bytes; 0 when none was replaced."""
    snapshot: tuple[str, int] | None = None
    """The name and charged size of the entry that holds the files a `@modifies` task changes, as they were before
    the run; None when the run stored none."""
    restored: bool = False
    """Whether the invoker made the envelope for a run it found up to date or restored."""
    error: ErrorInfo | None = None
    """What went wrong; None when the run succeeded."""
    warnings: tuple = ()
    """The warnings the run emitted."""
    started: float = 0.0
    """When the run started, as seconds since the epoch."""
    duration: float = 0.0
    """How long the run took, in seconds."""


def cached_envelope(run_id: RunId, entry: Entry, name: str) -> ResultEnvelope:
    """Build the envelope of a run whose result came from the cache instead of from a worker.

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
    """Wrap a payload in a frame: its length as eight bytes, then the payload.

    Args:
        payload: The bytes to send.

    Returns:
        The bytes to write to the pipe.
    """
    return _LENGTH.pack(len(payload)) + payload


def read_frame(fp: BinaryIO) -> bytes | None:
    """Read the next frame from a blocking binary file.

    Args:
        fp: The file, positioned at the start of a frame.

    Returns:
        The frame's payload; None at end of file, including when the file ends inside a frame.
    """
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
        """Start with no bytes buffered."""
        self._data = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        """Add bytes read from the pipe and find the frames that are now complete.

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


def result_path(spec: str) -> str:
    """Find where the job that reads a spec file writes its result.

    Args:
        spec: The path of the spec file.

    Returns:
        The path of the result file, next to the spec.
    """
    return os.path.splitext(spec)[0] + RESULT_SUFFIX


def write_spec(path: str, root: str, items: Sequence[WorkItem]) -> None:
    """Write the spec file of a farm job: the header, then the pickled list of work items.

    The file appears under its name only when it is complete.

    Args:
        path: The spec file to write.
        root: The project root, which goes into the header.
        items: The work items of the job.

    Raises:
        OSError: The file can't be written.
    """
    atomic.write_atomic(path, header_line(root) + encode_frame(pickle.dumps(list(items))))


def read_spec(path: str, root: str) -> list[WorkItem]:
    """Read the work items of a spec file, after checking its header.

    Nothing is unpickled before the header has passed.

    Args:
        path: The spec file.
        root: The project root the job serves.

    Returns:
        The work items.

    Raises:
        HeaderError: The file is from another protocol, Zest version or project root, or isn't a spec.
        OSError: The file can't be read.
    """
    with open(path, "rb") as f:
        check_header(f.readline(), root)
        frame = read_frame(f)
    if frame is None:
        raise HeaderError("the spec file is incomplete")
    return pickle.loads(frame)


def write_result(path: str, envelopes: Sequence[ResultEnvelope]) -> None:
    """Write the result file of a farm job: the pickled list of the result envelopes, one per work item.

    The file appears under its name only when it is complete.

    Args:
        path: The result file to write.
        envelopes: The result of each work item, in the order of the spec.

    Raises:
        OSError: The file can't be written.
    """
    atomic.write_atomic(path, encode_frame(pickle.dumps(list(envelopes))))


def read_result(path: str) -> list[ResultEnvelope] | None:
    """Read the result file of a farm job.

    Args:
        path: The result file.

    Returns:
        The envelopes, in the order of the spec; None when the file doesn't exist or isn't complete, which is
        what a job that never ran or died leaves.
    """
    try:
        with open(path, "rb") as f:
            frame = read_frame(f)
    except FileNotFoundError:
        return None
    return None if frame is None else pickle.loads(frame)
