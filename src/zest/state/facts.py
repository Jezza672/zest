"""The facts interface (wiki Architecture §9): what the state holds about a run, as plain data.

The decision function takes these facts and doesn't see the state itself. A lookup reads an entry's header and
a location's manifest; it opens nothing else.
"""

import os
from collections.abc import Sequence

from zest.state import entries, manifests
from zest.state.layout import Layout

# The state of an output location, relative to an entry.
HOLDS = "holds"  # the manifest names the entry and every file is as the manifest lists it
BEING_WRITTEN = "being-written"  # a writer replaced the manifest and hasn't finished
OTHER = "other"  # the location holds something else, or there is no manifest and the location exists
MISSING = "missing"  # no manifest and nothing at the location


def lookup(layout: Layout, task_id: str, task: str, key: str, values: entries.Values) -> entries.Header | None:
    """The header of the entry for `key`, if there is one and it is for this task and these values.

    An entry whose task, key or values differ is a hash clash and counts as a miss.
    """
    header = entries.read_header(layout, task_id, key)
    if header is None or header.task != task or header.key != key or header.values != values:
        return None
    return header


def location_state(layout: Layout, location: str, entry: str | None, check_files: bool) -> str:
    """How `location` stands against the entry named `entry`.

    With `check_files`, every file is compared with the manifest by its stat, and an extra file makes the
    location `OTHER`. Without it the manifest alone decides.
    """
    manifest = manifests.read(layout, location)
    if manifest is None:
        return OTHER if os.path.lexists(location) else MISSING
    if manifest.state == manifests.BEING_WRITTEN:
        return BEING_WRITTEN
    if entry is None or manifest.entry != entry:
        return OTHER
    if check_files and manifests.scan(location) != manifest.files:
        return OTHER
    return HOLDS


def location_states(layout: Layout, locations: Sequence[str], entry: str | None, check_files: bool) -> tuple[str, ...]:
    """`location_state` for each of `locations`."""
    return tuple(location_state(layout, loc, entry, check_files) for loc in locations)
