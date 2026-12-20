"""The decision function (wiki Architecture §5): what happens to a run, from facts about it.

The outcomes are evaluate, up to date, restore, run and unknown. The facts a decision needs from the state
(the entry for the run's key and the state of each output location) arrive as plain data, so the function
doesn't read anything.
"""

from enum import StrEnum
from typing import NamedTuple

from zest.core.ir import Flag, Kind


class Outcome(StrEnum):
    """What happens to a run."""

    EVALUATE = "evaluate"
    UP_TO_DATE = "up-to-date"
    RESTORE = "restore"
    RUN = "run"
    UNKNOWN = "unknown"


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


class Facts(NamedTuple):
    """What `decide` knows about a run."""

    phase: Phase = Phase.EXECUTE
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
    """The outcome for a run and the reason for it."""

    outcome: Outcome
    reason: tuple
    """A code and plain data, for example ("always",) or ("pending", run_id)."""


def decide(facts: Facts) -> Decision:
    """The outcome for one run.

    Sources are evaluated on every invocation. A run that is `@always`, interactive, downstream of an
    interactive run or forced by `--rerun` runs, as does a task that isn't cached and one that declares
    `@modifies` outputs. A cached task with a pending run is unknown. Otherwise a cached task whose
    key has no entry runs; with an entry, it is up to date when every output location holds the entry and is
    restored when one doesn't.
    """
    if facts.kind == Kind.SOURCE:
        return Decision(Outcome.EVALUATE, ("source",))
    if facts.flags & Flag.INTERACTIVE:
        return Decision(Outcome.RUN, ("interactive",))
    if facts.downstream_of_interactive:
        return Decision(Outcome.RUN, ("downstream-of-interactive",))
    if facts.rerun:
        return Decision(Outcome.RUN, ("rerun",))
    if facts.flags & Flag.ALWAYS:
        return Decision(Outcome.RUN, ("always",))
    if not facts.flags & Flag.CACHED:
        return Decision(Outcome.RUN, ("not-cached",))
    if facts.modifies is not None:
        return Decision(Outcome.RUN, ("modifies",))
    if facts.pending is not None:
        return Decision(Outcome.UNKNOWN, ("pending", facts.pending))
    if facts.key is None or facts.entry is None:
        return Decision(Outcome.RUN, ("no-entry",))
    if all(state == LocationState.HOLDS for state in facts.locations):
        return Decision(Outcome.UP_TO_DATE, ("up-to-date",))
    return Decision(Outcome.RESTORE, ("restore",))
