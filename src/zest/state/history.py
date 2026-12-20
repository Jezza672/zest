"""Run records, history and listings (wiki Architecture §6, J34).

Each run, cached or not and failed or not, makes a run record: its key components, outcome, start time and
duration, and the log it wrote. History keeps one small file per parameter assignment, `history/<task>/<assignment>`,
and each run replaces it with its own record, so history grows with parameter assignments rather than runs.

Large key components, such as the per-file digests behind a source's result, are stored once in
`state/listings/` and the record refers to them by digest. A record names everything it refers to: its log,
its listings and the Zestfile snapshots it ran from, so that the tidy-up can tell what is still wanted.
"""

import json
import os
import time
from enum import StrEnum
from typing import NamedTuple

from zest.state import atomic
from zest.state.layout import Layout

FORMAT = 1


class Outcome(StrEnum):
    """How a recorded run ended."""

    OK = "ok"
    FAILED = "failed"


class RunRecord(NamedTuple):
    """A run as it is remembered."""

    task: str
    """The task's name."""
    task_id: str
    """The task's id."""
    assignment: str
    """The digest of the run's keyed parameter assignment, which names the history file."""
    values: tuple[tuple[str, str], ...]
    """The (name, text) pairs of the run's keyed values."""
    outcome: Outcome
    """How the run ended."""
    started: float
    """When the run started, as seconds since the epoch."""
    duration: float
    """How long the run took, in seconds."""
    key: str | None
    """The run's cache key in hex; None for a run that has no key."""
    components: dict[str, str] | None
    """The key component map, name to hex; None for a run that has no key."""
    log: str | None
    """The id of the run's stored log."""
    entry: str | None
    """The cache entry the run stored; None when it stored none."""
    listings: tuple[str, ...]
    """The digests of the listings the record refers to."""
    snapshots: tuple[str, ...]
    """The digests of the Zestfile snapshots the run ran from."""


def record_path(layout: Layout, task_id: str, assignment: str) -> str:
    """Find the history file for a parameter assignment.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        assignment: The assignment's digest.

    Returns:
        The path under `history/`.
    """
    return layout.sub("history", task_id, assignment)


def write(layout: Layout, record: RunRecord) -> None:
    """Replace the history of the record's parameter assignment with the record.

    Args:
        layout: The project's `.zest/`.
        record: The run's record.
    """
    path = record_path(layout, record.task_id, record.assignment)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = {"format": FORMAT, **record._asdict()}
    atomic.write_atomic(path, json.dumps(raw).encode())


def read(layout: Layout, task_id: str, assignment: str) -> RunRecord | None:
    """Read the latest record of a parameter assignment.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.
        assignment: The assignment's digest.

    Returns:
        The record; None when there is none or it can't be read.
    """
    try:
        with open(record_path(layout, task_id, assignment), "rb") as f:
            raw = json.load(f)
        if raw.pop("format") != FORMAT:
            return None
        raw["outcome"] = Outcome(raw["outcome"])
        raw["values"] = tuple(tuple(v) for v in raw["values"])
        raw["listings"] = tuple(raw["listings"])
        raw["snapshots"] = tuple(raw["snapshots"])
        return RunRecord(**raw)
    except OSError, ValueError, KeyError, TypeError:
        return None


def listing_path(layout: Layout, digest: str) -> str:
    """Find the stored listing with a digest.

    Args:
        layout: The project's `.zest/`.
        digest: The listing's digest.

    Returns:
        The path under `state/listings/`.
    """
    return layout.sub("state", "listings", digest)


def store_listing(layout: Layout, digest: str, data: bytes) -> None:
    """Keep a listing, once.

    One that is already stored is touched, so that the tidy-up sees it was used just now.

    Args:
        layout: The project's `.zest/`.
        digest: The listing's digest.
        data: The listing's bytes.
    """
    path = listing_path(layout, digest)
    if os.path.exists(path):
        try:
            now = time.time()
            os.utime(path, (now, now))
            return
        except FileNotFoundError:
            pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic.create_exclusive(path, data)


def read_listing(layout: Layout, digest: str) -> bytes | None:
    """Read a stored listing.

    Args:
        layout: The project's `.zest/`.
        digest: The listing's digest.

    Returns:
        The listing's bytes; None when it isn't stored.
    """
    try:
        with open(listing_path(layout, digest), "rb") as f:
            return f.read()
    except OSError:
        return None
