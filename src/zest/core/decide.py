"""Chooses what happens to a run before it starts (wiki Architecture §5).

`action_for` takes `RunFacts` and returns a `Decision`: an `Action` and the `Reason` for it. The facts the
decision needs from the state (the entry for the run's key and the state of each output location) arrive as
values, so the function doesn't read anything.
"""

from enum import StrEnum
from typing import NamedTuple

from zest.core.ir import Flag, Kind


class Action(StrEnum):
    """What happens to a run."""

    EVALUATE = "evaluate"
    UP_TO_DATE = "up-to-date"
    RESTORE = "restore"
    RUN = "run"
    UNKNOWN = "unknown"


class Reason(StrEnum):
    """Why a run gets its `Action`."""

    SOURCE = "source"
    INTERACTIVE = "interactive"
    DOWNSTREAM_OF_INTERACTIVE = "downstream-of-interactive"
    RERUN = "rerun"
    ALWAYS = "always"
    NOT_CACHED = "not-cached"
    MODIFIES = "modifies"
    PENDING = "pending"
    NO_ENTRY = "no-entry"
    UP_TO_DATE = "up-to-date"
    RESTORE = "restore"


class Phase(StrEnum):
    """Whether the decision is for `--plan` or for executing."""

    PLAN = "plan"
    EXECUTE = "execute"


class LocationState(StrEnum):
    """How an output location stands against the entry for the run's key (the values `state.facts` reports).

    `state.facts.LocationState` has the same members. Each is declared where it is used because `core` and `state`
    don't depend on each other (wiki Architecture §1, Layers); the values are the strings that cross between them.
    """

    HOLDS = "holds"
    BEING_WRITTEN = "being-written"
    OTHER = "other"
    MISSING = "missing"


class RunFacts(NamedTuple):
    """What `action_for` knows about a run."""

    kind: Kind = Kind.TASK
    flags: Flag = Flag(0)
    rerun: bool = False
    force: bool = False
    downstream_of_interactive: bool = False
    pending: str | None = None
    """The id of a run that hasn't finished and that the run's cache key depends on; None when every input is known."""
    key: bytes | None = None
    """The cache key; None when it hasn't been computed."""
    entry: object | None = None
    """Something other than None when an entry for the key exists, was read and belongs to this task and these values."""
    locations: tuple[str, ...] = ()
    """The `LocationState` value of each output location against that entry, read from the location's manifest alone when planning and checked file by file when executing; a location that is being written never holds it."""
    modifies: object | None = None
    """Something other than None for a run that declares `@modifies` outputs."""


class Decision(NamedTuple):
    """The action for a run, the reason for it and the facts that explain the reason."""

    action: Action
    reason: Reason
    detail: tuple[str, ...] = ()
    """For `Reason.PENDING`, the id of the pending run; empty otherwise."""


def action_for(facts: RunFacts) -> Decision:
    """Chooses what happens to a run before it starts: evaluate it, run it, restore it, find it up to date, or
    leave it unknown while a run it depends on is pending.

    The rules apply in this order, and the first that matches decides:

    1. A source is evaluated.
    2. An interactive task runs.
    3. A run downstream of an interactive run runs.
    4. A run forced by `--rerun` runs.
    5. An `@always` task runs.
    6. A task that isn't cached runs.
    7. A task that declares `@modifies` outputs runs.
    8. A run with a pending run is unknown; `detail` holds the pending run's id.
    9. A run whose key is unknown or has no entry runs.
    10. A run whose output locations all hold the entry is up to date.
    11. Otherwise the run is restored.

    Args:
        facts: What is known about the run: its kind and flags, the options in force, and the entry and
            output location states read from the state.

    Returns:
        The action, the reason for it, and the pending run's id for `Reason.PENDING`.
    """
    if facts.kind == Kind.SOURCE:
        return Decision(Action.EVALUATE, Reason.SOURCE)
    if facts.flags & Flag.INTERACTIVE:
        return Decision(Action.RUN, Reason.INTERACTIVE)
    if facts.downstream_of_interactive:
        return Decision(Action.RUN, Reason.DOWNSTREAM_OF_INTERACTIVE)
    if facts.rerun:
        return Decision(Action.RUN, Reason.RERUN)
    if facts.flags & Flag.ALWAYS:
        return Decision(Action.RUN, Reason.ALWAYS)
    if not facts.flags & Flag.CACHED:
        return Decision(Action.RUN, Reason.NOT_CACHED)
    if facts.modifies is not None:
        return Decision(Action.RUN, Reason.MODIFIES)
    if facts.pending is not None:
        return Decision(Action.UNKNOWN, Reason.PENDING, (facts.pending,))
    if facts.key is None or facts.entry is None:
        return Decision(Action.RUN, Reason.NO_ENTRY)
    if all(state == LocationState.HOLDS for state in facts.locations):
        return Decision(Action.UP_TO_DATE, Reason.UP_TO_DATE)
    return Decision(Action.RESTORE, Reason.RESTORE)
