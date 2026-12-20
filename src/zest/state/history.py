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

from zest.state import atomic, records
from zest.state.layout import Layout

FORMAT = 1


class Outcome(StrEnum):
    """How a recorded run ended."""

    OK = "ok"
    FAILED = "failed"


class RunRecord(NamedTuple):
    """A run as it is remembered. `components` is the key component map (name to hex), None for a run that
    has no key. `entry` names the cache entry the run stored, None when it stored none. `values` are the
    (name, text) pairs of the run's keyed values."""

    task: str
    task_id: str
    assignment: str
    values: tuple[tuple[str, str], ...]
    outcome: Outcome
    started: float
    duration: float
    key: str | None
    components: dict[str, str] | None
    log: str | None
    entry: str | None
    listings: tuple[str, ...]
    snapshots: tuple[str, ...]


def record_path(layout: Layout, task_id: str, assignment: str) -> str:
    return layout.sub("history", task_id, assignment)


def write(layout: Layout, record: RunRecord) -> None:
    """Replace the history of the record's parameter assignment with `record`."""
    path = record_path(layout, record.task_id, record.assignment)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = {"format": FORMAT, **record._asdict()}
    atomic.write_atomic(path, json.dumps(raw).encode())


def read(layout: Layout, task_id: str, assignment: str) -> RunRecord | None:
    """The latest record of a parameter assignment.

    Args:
        layout: The `.zest/` directory.
        task_id: The task's id.
        assignment: The digest of the parameter assignment.

    Returns:
        The record, or None when there is none, or its bytes don't parse or are of another format.
    """
    raw = records.read_json(record_path(layout, task_id, assignment), FORMAT)
    if raw is None:
        return None
    del raw["format"]
    raw["outcome"] = Outcome(raw["outcome"])
    raw["values"] = tuple(tuple(v) for v in raw["values"])
    raw["listings"] = tuple(raw["listings"])
    raw["snapshots"] = tuple(raw["snapshots"])
    return RunRecord(**raw)


def listing_path(layout: Layout, digest: str) -> str:
    return layout.sub("state", "listings", digest)


def store_listing(layout: Layout, digest: str, data: bytes) -> None:
    """Keep the listing `digest`, once. One that is already stored is touched, so that the tidy-up sees it was
    used just now."""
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
    try:
        with open(listing_path(layout, digest), "rb") as f:
            return f.read()
    except OSError:
        return None
