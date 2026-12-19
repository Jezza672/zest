"""The decision function (wiki Architecture §5): what happens to a run, from facts about it.

The outcomes are evaluate, up to date, restore, run and unknown. The facts a decision needs from the state
(the entry for the run's key and the state of each output location) arrive as plain data, so the function
doesn't read anything.
"""

from collections import namedtuple

from zest.core.ir import ALWAYS, CACHED, INTERACTIVE_FLAG, SOURCE

# Outcome
EVALUATE = "evaluate"
UP_TO_DATE = "up-to-date"
RESTORE = "restore"
RUN = "run"
UNKNOWN = "unknown"

# Phase
PLAN = "plan"
EXECUTE = "execute"

# LocationState: how an output location stands against the entry for the run's key
HOLDS = "holds"
BEING_WRITTEN = "being-written"
OTHER = "other"
MISSING = "missing"

Facts = namedtuple(
    "Facts",
    "phase kind flags rerun force downstream_of_interactive pending key entry locations modifies",
    defaults=(EXECUTE, 0, 0, False, False, False, None, None, None, (), None),
)
Facts.__doc__ = """What decide knows about a run.

`pending` is the id of a run that hasn't finished and that the run's cache key depends on, or None when every
input is known. `key` is the cache key, None when it hasn't been computed. `entry` is something other than None
when an entry for the key exists, was read and belongs to this task and these values. `locations` holds the
state of each output location against that entry (HOLDS, BEING_WRITTEN, OTHER or MISSING), read from the
location's manifest alone when planning and checked file by file when executing. A location that is being
written never holds the entry. `modifies` is
something other than None for a run that declares `@modifies` outputs."""

Decision = namedtuple("Decision", "outcome reason")
Decision.__doc__ = """`reason` is a code and plain data, for example ("always",) or ("pending", run_id)."""


def decide(facts: Facts) -> Decision:
    """The outcome for one run.

    Sources are evaluated on every invocation. A run that is `@always`, interactive, downstream of an
    interactive run or forced by `--rerun` runs, as does a task that isn't cached and one that declares
    `@modifies` outputs. A cached task with a pending run is unknown. Otherwise a cached task whose
    key has no entry runs; with an entry, it is up to date when every output location holds the entry and is
    restored when one doesn't.
    """
    if facts.kind == SOURCE:
        return Decision(EVALUATE, ("source",))
    if facts.flags & INTERACTIVE_FLAG:
        return Decision(RUN, ("interactive",))
    if facts.downstream_of_interactive:
        return Decision(RUN, ("downstream-of-interactive",))
    if facts.rerun:
        return Decision(RUN, ("rerun",))
    if facts.flags & ALWAYS:
        return Decision(RUN, ("always",))
    if not facts.flags & CACHED:
        return Decision(RUN, ("not-cached",))
    if facts.modifies is not None:
        return Decision(RUN, ("modifies",))
    if facts.pending is not None:
        return Decision(UNKNOWN, ("pending", facts.pending))
    if facts.key is None or facts.entry is None:
        return Decision(RUN, ("no-entry",))
    if all(state == HOLDS for state in facts.locations):
        return Decision(UP_TO_DATE, ("up-to-date",))
    return Decision(RESTORE, ("restore",))
