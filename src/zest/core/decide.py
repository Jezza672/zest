"""The decision function (architecture.md §5): what happens to a run, from facts about it.

The outcomes are evaluate, run and unknown: a run is never restored or found up to date.
"""

from collections import namedtuple

from zest.core.ir import ALWAYS, CACHED, INTERACTIVE_FLAG, SOURCE

# Outcome
EVALUATE = "evaluate"
RUN = "run"
UNKNOWN = "unknown"

# Phase
PLAN = "plan"
EXECUTE = "execute"

Facts = namedtuple(
    "Facts",
    "phase kind flags rerun force downstream_of_interactive pending",
    defaults=(EXECUTE, 0, 0, False, False, False, None),
)
Facts.__doc__ = """What decide knows about a run. `pending` is the id of a run that hasn't finished and that the
run's cache key depends on, or None when every input is known."""

Decision = namedtuple("Decision", "outcome reason")
Decision.__doc__ = """`reason` is a code and plain data, for example ("always",) or ("pending", run_id)."""


def decide(facts: Facts) -> Decision:
    """The outcome for one run.

    Sources are evaluated on every invocation. A run that is `@always`, interactive, downstream of an
    interactive run or forced by `--rerun` runs, as does a task that isn't cached. A cached task
    with a pending run is unknown. A cached task whose inputs are all known has no stored entry to restore,
    so it runs.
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
    if facts.pending is not None:
        return Decision(UNKNOWN, ("pending", facts.pending))
    return Decision(RUN, ("no-entry",))
