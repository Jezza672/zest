"""Cache keys as named component maps (wiki Architecture §5, J19).

A cache key is the digest of a map from component names to bytes. The map is kept in the run's record, so
`--why` compares the current map with the map of the last run and names what differs. Plain bytes and strings
only.

Component names:

- `task`, `key-format`, `code`, `version`
- `param:<name>` for each keyed parameter value, and `args` for the pass-through arguments
- `location:out`, `location:creates:<path>`, `location:modifies:<dir>`
- `content:<label>`: the digest of the content of every `Path` an input holds
- `result:<label>`: the result digest of each dependency and source
"""

import hashlib
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import NamedTuple

from zest.core.encoding import Encoded

FORMAT = 1  # the version of Zest's key format; it is the `key-format` component

ComponentMap = Mapping[str, bytes]


class ComponentKind(StrEnum):
    """The kind of a component: the part of its name before the first colon."""

    TASK = "task"
    KEY_FORMAT = "key-format"
    CODE = "code"
    VERSION = "version"
    PARAM = "param"
    ARGS = "args"
    LOCAL = "local"
    LOCATION = "location"
    RESULT = "result"
    CONTENT = "content"


class ContentKind(StrEnum):
    """What a `Path` given to a run turned out to be. The words are hashed into content components."""

    MISSING = "missing"
    FILE = "file"
    DIR = "dir"


class ChangeKind(StrEnum):
    """How a component differs between two maps."""

    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


class Change(NamedTuple):
    """One component that differs between two maps."""

    name: str
    """The component's name."""
    kind: ChangeKind
    """Whether the component was added, removed or changed."""
    old: bytes | None
    """The component's bytes in the old map; None where it is missing."""
    new: bytes | None
    """The component's bytes in the new map; None where it is missing."""


def _frame(*parts: bytes) -> bytes:
    """Join byte strings, each preceded by its length, so that no two sequences give the same bytes.

    Args:
        *parts: The byte strings to join.

    Returns:
        Each part's 8-byte length followed by the part, joined in order.
    """
    return b"".join(len(p).to_bytes(8, "big") + p for p in parts)


def key(components: ComponentMap) -> bytes:
    """Compute the cache key of a component map.

    The key is the digest of the entries in name order, each name and value framed by its length.

    Args:
        components: The component names and their bytes.

    Returns:
        The key.
    """
    h = hashlib.sha256()
    for name in sorted(components):
        h.update(_frame(name.encode(), components[name]))
    return h.digest()


def diff(old: ComponentMap, new: ComponentMap) -> list[Change]:
    """Find the components that differ between two maps.

    Args:
        old: The map of the earlier run.
        new: The map to compare it with.

    Returns:
        One change for each component that differs, in name order.
    """
    changes = []
    for name in sorted(old.keys() | new.keys()):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        kind = ChangeKind.ADDED if before is None else ChangeKind.REMOVED if after is None else ChangeKind.CHANGED
        changes.append(Change(name, kind, before, after))
    return changes


def combine(parts: Iterable[bytes]) -> bytes:
    """Join digests or other bytes into one digest, keeping their order.

    Args:
        parts: The bytes to join.

    Returns:
        The SHA-256 digest of the length-framed parts.
    """
    return hashlib.sha256(_frame(*parts)).digest()


def result_digest(value: bytes, outputs: bytes) -> bytes:
    """Compute the digest that stands for a run's result, which is what its dependants receive.

    Args:
        value: The digest of the run's return value.
        outputs: The digest of the run's output files.

    Returns:
        The combined digest of `value` and `outputs`.
    """
    return combine([b"result", value, outputs])


def assignment_digest(assignment: Iterable[tuple[str, Encoded]], keyed: Iterable[str]) -> str:
    """Compute the name, in hex, under which history keeps the latest run of a parameter assignment.

    It covers the keyed values only, so a run that differs in an `Unkeyed` value replaces the record of the
    other, as it shares its output location.

    Args:
        assignment: Every parameter's name and encoded value.
        keyed: The names of the parameters that count; the others are left out.

    Returns:
        32 hex characters.
    """
    wanted = set(keyed)
    h = hashlib.sha256()
    for name, encoded in sorted(assignment, key=lambda item: item[0]):
        if name in wanted:
            h.update(_frame(name.encode(), encoded.data))
    return h.hexdigest()[:32]
