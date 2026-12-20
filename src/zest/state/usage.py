"""Usage records (wiki Architecture §6): one immutable record per invocation, naming the entries it used, the time
each saved and the bytes it stored. The tidy-up folds them into per-task totals; nothing here keeps counters."""

import json
import os
from collections.abc import Sequence
from typing import NamedTuple

from zest.state import atomic, records
from zest.state.layout import Layout

FORMAT = 1


class Used(NamedTuple):
    """An entry an invocation restored or found up to date, and the seconds that saved."""

    entry: str
    saved: float


class UsageRecord(NamedTuple):
    invocation: str
    used: tuple[Used, ...]
    stored: tuple[tuple[str, int], ...]
    """Entry and its size, for each entry the invocation stored."""


def write(layout: Layout, invocation: str, used: Sequence[Used], stored: Sequence[tuple[str, int]]) -> str:
    """Write the record of an invocation and return its path."""
    directory = layout.sub("usage")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, invocation)
    raw = {
        "format": FORMAT,
        "invocation": invocation,
        "used": [list(u) for u in used],
        "stored": [list(s) for s in stored],
    }
    atomic.write_atomic(path, json.dumps(raw).encode())
    return path


def read(path: str) -> UsageRecord | None:
    """Read the record of an invocation.

    Args:
        path: The record's file, as `write` returned it.

    Returns:
        The record, or None when the file is missing, its bytes don't parse or it is of another format.
    """
    raw = records.read_json(path, FORMAT)
    if raw is None:
        return None
    return UsageRecord(
        raw["invocation"],
        tuple(Used(e, s) for e, s in raw["used"]),
        tuple((e, int(n)) for e, n in raw["stored"]),
    )
