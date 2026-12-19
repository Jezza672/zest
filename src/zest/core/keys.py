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
from collections import namedtuple
from collections.abc import Iterable, Mapping

from zest.core.encoding import Encoded

FORMAT = 1  # the version of Zest's key format; it is the `key-format` component

ComponentMap = Mapping[str, bytes]

ADDED = "added"
REMOVED = "removed"
CHANGED = "changed"

Change = namedtuple("Change", "name kind old new")
Change.__doc__ = """One component that differs between two maps. `kind` is ADDED, REMOVED or CHANGED; `old` and `new`
are the component's bytes, None where it is missing."""


def _frame(*parts: bytes) -> bytes:
    return b"".join(len(p).to_bytes(8, "big") + p for p in parts)


def key(components: ComponentMap) -> bytes:
    """The digest of a component map: its entries in name order, each name and value framed by length."""
    h = hashlib.sha256()
    for name in sorted(components):
        h.update(_frame(name.encode(), components[name]))
    return h.digest()


def diff(old: ComponentMap, new: ComponentMap) -> list[Change]:
    """The components that differ between `old` and `new`, in name order."""
    changes = []
    for name in sorted(old.keys() | new.keys()):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        kind = ADDED if before is None else REMOVED if after is None else CHANGED
        changes.append(Change(name, kind, before, after))
    return changes


def combine(parts: Iterable[bytes]) -> bytes:
    """One digest for a sequence of digests or other bytes, which keeps their order."""
    return hashlib.sha256(_frame(*parts)).digest()


def result_digest(value: bytes, outputs: bytes) -> bytes:
    """A run's result digest: the digest of its return value and the digest of its output files."""
    return combine([b"result", value, outputs])


def assignment_digest(assignment: Iterable[tuple[str, Encoded]], keyed: Iterable[str]) -> str:
    """The name, in hex, under which history keeps the latest run of a parameter assignment.

    It covers the keyed values only, so a run that differs in an `Unkeyed` value replaces the record of the
    other, as it shares its output location.
    """
    wanted = set(keyed)
    h = hashlib.sha256()
    for name, encoded in sorted(assignment, key=lambda item: item[0]):
        if name in wanted:
            h.update(_frame(name.encode(), encoded.data))
    return h.hexdigest()[:32]
