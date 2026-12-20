"""Reads what the state holds about a run, as the facts the decision function takes (wiki Architecture §9).

The decision function takes these facts and doesn't see the state itself. A lookup reads an entry's header and
a location's manifest; it opens nothing else.
"""

import os
from collections.abc import Mapping, Sequence
from enum import StrEnum

from zest.state import entries, manifests
from zest.state.layout import Layout


class LocationState(StrEnum):
    """The state of an output location, relative to an entry.

    `core.decide.LocationState` has the same members. Each is declared where it is used because `core` and `state`
    don't depend on each other (wiki Architecture §1, Layers); the values are the strings that cross between them.
    """

    HOLDS = "holds"  # the manifest names the entry and every file is as the manifest lists it
    BEING_WRITTEN = "being-written"  # a writer replaced the manifest and hasn't finished
    OTHER = "other"  # the location holds something else, or there is no manifest and the location exists
    MISSING = "missing"  # no manifest and nothing at the location


def lookup(layout: Layout, task_id: str, task: str, key: str, values: entries.Values) -> entries.Header | None:
    """Find the header of the entry for a key.

    An entry whose task, key or values differ is a hash clash and counts as a miss.

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id, which names the directory the entry is in.
        task: The task's name.
        key: The run's cache key, in hex.
        values: The keyed parameter values of the run.

    Returns:
        The header; None when there is no entry, or it belongs to another task or other values.
    """
    header = entries.read_header(layout, task_id, key)
    if header is None or header.task != task or header.key != key or header.values != values:
        return None
    return header


def location_state(layout: Layout, location: str, entry: str | None, check_files: bool) -> LocationState:
    """Say how an output location stands against an entry.

    With `check_files`, every file is compared with the manifest by its stat, and an extra file makes the
    location `OTHER`. Without it the manifest alone decides.

    Args:
        layout: The project's `.zest/`.
        location: The output location's absolute path.
        entry: The entry's name; None when there is no entry.
        check_files: Compare the files with the manifest.

    Returns:
        The state of the location.
    """
    return state_against(location, manifests.read(layout, location), entry, check_files)


def state_against(
    location: str, manifest: manifests.Manifest | None, entry: str | None, check_files: bool
) -> LocationState:
    """Say how an output location stands against an entry, for a location whose manifest has been read already.

    Args:
        location: The output location's absolute path.
        manifest: The location's manifest; None when it has none.
        entry: The entry's name; None when there is no entry.
        check_files: Compare the files with the manifest.

    Returns:
        `MISSING` when there is no manifest and nothing at the location; `OTHER` when there is no manifest but
        something is there, when the manifest names another entry, or when `check_files` finds the files differ;
        `BEING_WRITTEN` when the manifest says a run is writing the location; otherwise `HOLDS`.
    """
    if manifest is None:
        return LocationState.OTHER if os.path.lexists(location) else LocationState.MISSING
    if manifest.state == manifests.ManifestState.BEING_WRITTEN:
        return LocationState.BEING_WRITTEN
    if entry is None or manifest.entry != entry:
        return LocationState.OTHER
    if check_files and not manifests.matches(location, manifest):
        return LocationState.OTHER
    return LocationState.HOLDS


def location_states(
    layout: Layout,
    locations: Sequence[str],
    entry: str | None,
    check_files: bool,
    read: Mapping[str, manifests.Manifest | None] | None = None,
) -> tuple[LocationState, ...]:
    """Say how each of some output locations stands against an entry.

    Args:
        layout: The project's `.zest/`.
        locations: The locations' absolute paths.
        entry: The entry's name; None when there is no entry.
        check_files: Compare the files with the manifests.
        read: The manifests already read, by location, with None for a location that has none. These aren't read
            again.

    Returns:
        One state for each location, in order.
    """
    known = read or {}
    return tuple(
        state_against(loc, known[loc], entry, check_files)
        if loc in known
        else location_state(layout, loc, entry, check_files)
        for loc in locations
    )
