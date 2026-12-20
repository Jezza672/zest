"""Usage records, one for each invocation (wiki Architecture §6).

A record names the entries the invocation used, the time each saved and the bytes it stored. It isn't changed
after it is written. The tidy-up folds the records into per-task totals; nothing here keeps counters.
"""

import json
import os
from collections.abc import Sequence
from typing import NamedTuple

from zest.state import atomic
from zest.state.layout import Layout


class Used(NamedTuple):
    """An entry an invocation restored or found up to date, and the seconds that saved."""

    entry: str
    saved: float


class UsageRecord(NamedTuple):
    """What one invocation used and stored."""

    invocation: str
    """The invocation's id."""
    used: tuple[Used, ...]
    """The entries it restored or found up to date."""
    stored: tuple[tuple[str, int], ...]
    """Entry and its size, for each entry the invocation stored."""


def write(layout: Layout, invocation: str, used: Sequence[Used], stored: Sequence[tuple[str, int]]) -> str:
    """Write the record of an invocation.

    Args:
        layout: The project's `.zest/`.
        invocation: The invocation's id.
        used: The entries it restored or found up to date.
        stored: The entries it stored, with their sizes.

    Returns:
        The record's path.
    """
    directory = layout.sub("usage")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, invocation)
    raw = {"format": 1, "invocation": invocation, "used": [list(u) for u in used], "stored": [list(s) for s in stored]}
    atomic.write_atomic(path, json.dumps(raw).encode())
    return path


def read(path: str) -> UsageRecord | None:
    """Read a usage record.

    Args:
        path: The record's path.

    Returns:
        The record; None when it is missing or can't be read.
    """
    try:
        with open(path, "rb") as f:
            raw = json.load(f)
        return UsageRecord(
            raw["invocation"],
            tuple(Used(e, s) for e, s in raw["used"]),
            tuple((e, int(n)) for e, n in raw["stored"]),
        )
    except OSError, ValueError, KeyError, TypeError:
        return None
