"""The decision to wait for another invocation's claim (wiki Architecture §6, *Claims*)."""

import pytest

from zest.core import decide
from zest.core.decide import Action, ClaimHolder, Reason, RunFacts
from zest.core.ir import Flag, Kind

HOLDER = ClaimHolder("inv-other", "run-1")


def test_a_run_whose_claim_is_held_waits_and_names_the_holders_invocation():
    decision = decide.action_for(RunFacts(flags=Flag.CACHED, claim=HOLDER))
    assert decision == decide.Decision(Action.WAIT, Reason.CLAIMED, ("inv-other",))


@pytest.mark.parametrize(
    "facts",
    [
        RunFacts(flags=Flag.CACHED | Flag.INTERACTIVE),
        RunFacts(flags=Flag.CACHED | Flag.ALWAYS),
        RunFacts(flags=Flag.CACHED, rerun=True),
        RunFacts(flags=Flag.CACHED, downstream_of_interactive=True),
        RunFacts(flags=Flag(0)),
        RunFacts(flags=Flag.CACHED, key=b"k", entry=object(), locations=("holds",)),
        RunFacts(flags=Flag.CACHED, pending="run-2"),
    ],
    ids=["interactive", "always", "rerun", "downstream of interactive", "not cached", "up to date", "pending"],
)
def test_every_kind_of_run_that_writes_is_serialised_with_the_holder(facts):
    """Interactive and `@always` runs aren't shared, but they don't write beside the holder either."""
    assert decide.action_for(facts._replace(claim=HOLDER)).action == Action.WAIT


def test_a_source_is_evaluated_whatever_is_claimed():
    assert decide.action_for(RunFacts(kind=Kind.SOURCE, claim=HOLDER)).action == Action.EVALUATE


def test_without_a_claim_the_run_is_decided_by_its_own_facts():
    assert decide.action_for(RunFacts(flags=Flag.CACHED)).action == Action.RUN
