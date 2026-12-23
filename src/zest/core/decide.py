"""Chooses what happens to a run before it starts (wiki Architecture §5).

`action_for` takes `RunFacts` and returns a `Decision`: an `Action` and the `Reason` for it. The facts the
decision needs from the state (the entry for the run's key, the state of each output location, and for a
`@modifies` task the recorded file states) arrive as values, so the function doesn't read anything.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import NamedTuple

from zest.core.ir import Flag, Kind


class Action(StrEnum):
    """What happens to a run."""

    EVALUATE = "evaluate"
    UP_TO_DATE = "up-to-date"
    RESTORE = "restore"
    RUN = "run"
    WAIT = "wait"  # another invocation holds a claim on what the run would write (wiki Architecture §6, *Claims*)
    UNKNOWN = "unknown"
    RESTORE_AFTER = "restore-after"  # `@modifies`: put the files of the recorded *after* state in place
    SKIP = "skip"  # `@modifies`: the files already have the change
    COMPLETE = "complete"  # `@modifies`: put the *after* files in place for the files that still have the old content
    STOP = "stop"  # `@modifies`: the files can't be put right safely, and running would apply the change twice


class Reason(StrEnum):
    """Why a run gets its `Action`."""

    SOURCE = "source"
    INTERACTIVE = "interactive"
    DOWNSTREAM_OF_INTERACTIVE = "downstream-of-interactive"
    CLAIMED = "claimed"
    RERUN = "rerun"
    ALWAYS = "always"
    NOT_CACHED = "not-cached"
    PENDING = "pending"
    NO_ENTRY = "no-entry"
    UP_TO_DATE = "up-to-date"
    RESTORE = "restore"
    NEW_CONTENT = "new-content"  # `@modifies`: the files match no recorded state
    BEFORE_STATE = "before-state"  # `@modifies`: the files are a recorded *before* state
    AFTER_STATE = "after-state"  # `@modifies`: the files are a recorded *after* state
    MIXED_STATE = "mixed-state"  # `@modifies`: some files have the *before* content and the rest the *after* content
    AFTER_EVICTED = "after-evicted"  # `@modifies`: the files that complete the change are no longer stored
    AMBIGUOUS_STATE = "ambiguous-state"  # `@modifies`: the files could be completed to more than one state


class LocationState(StrEnum):
    """How an output location stands against the entry for the run's key (the values `state.facts` reports).

    `state.facts.LocationState` has the same members. Each is declared where it is used because `core` and `state`
    don't depend on each other (wiki Architecture §1, Layers); the values are the strings that cross between them.
    """

    HOLDS = "holds"
    BEING_WRITTEN = "being-written"
    OTHER = "other"
    MISSING = "missing"


FileDigests = tuple[tuple[str, str], ...]
"""The state of a set of files: the absolute path and the hex content digest of each file, sorted by path."""


class ModifiesRecord(NamedTuple):
    """What the state recorded about one run of a `@modifies` task: the files before and after it."""

    id: str
    """Names the record; the digest of its *before* state in hex."""
    before: FileDigests
    """The files as they were before the run."""
    after: FileDigests
    """The files as the run left them."""
    stored: bool
    """Whether the files of the *after* state are in the cache, so that they can be put back."""


class ModifiesState(NamedTuple):
    """The files a `@modifies` task changes, as they are now, and every state recorded for the task's key."""

    current: FileDigests
    """The files the task's patterns match now."""
    records: tuple[ModifiesRecord, ...] = ()
    """The records under the run's key, in a fixed order."""


class ClaimHolder(NamedTuple):
    """Who holds a claim on what a run would write."""

    invocation: str
    """The id of the holder's invocation."""
    run: str
    """The id of the run the claim is for."""


class RunFacts(NamedTuple):
    """What `action_for` knows about a run."""

    kind: Kind = Kind.TASK
    flags: Flag = Flag(0)
    rerun: bool = False
    force: bool = False
    downstream_of_interactive: bool = False
    pending: str | None = None
    """The id of an unfinished run that the cache key depends on; None when every input is known."""
    key: bytes | None = None
    """The cache key; None when it hasn't been computed."""
    entry: object | None = None
    """Something other than None when an entry for the key exists and belongs to this task and these values."""
    locations: tuple[str, ...] = ()
    """The `LocationState` value of each output location against that entry.

    When planning, it is read from the location's manifest alone. When executing, the files are checked one by
    one. A location that is being written never holds the entry.
    """
    modifies: ModifiesState | None = None
    """The current files and recorded states of a run that declares `@modifies` outputs; None for any other run."""
    claim: ClaimHolder | None = None
    """The holder of a claim that excludes one of the run's; None when no invocation holds one."""


class Decision(NamedTuple):
    """The action for a run, the reason for it and the facts that explain the reason."""

    action: Action
    reason: Reason
    detail: tuple[str, ...] = ()
    """What the reason refers to.

    For `Reason.PENDING`, the id of the pending run. For `Reason.CLAIMED`, the id of the invocation that holds the
    claim. For `RESTORE_AFTER`, `SKIP` and `COMPLETE`, the id of the `ModifiesRecord` to use. For `STOP`, the
    paths of the files that differ. Empty otherwise.
    """


def action_for(facts: RunFacts) -> Decision:
    """Choose what happens to a run before it starts.

    The result is one of: evaluate it, run it, restore it, find it up to date, wait for another invocation that
    holds a claim on what it would write, or leave it unknown while a run it depends on is pending. A task that
    declares `@modifies` outputs can also be skipped, have its recorded *after* state restored or completed, or be
    stopped with an error.

    The rules apply in this order, and the first that matches decides:

    1. A source is evaluated.
    2. A run whose claim another invocation holds waits; `detail` holds that invocation's id. Interactive and
       `@always` runs wait too: they are serialised with the holder, not shared.
    3. An interactive task runs.
    4. A run downstream of an interactive run runs.
    5. A run forced by `--rerun` runs.
    6. An `@always` task runs.
    7. A task that isn't cached runs.
    8. A run whose cache key depends on a run that hasn't finished is unknown; `detail` holds that run's id.
    9. A task that declares `@modifies` outputs is decided from its recorded states (`modifies_action`).
    10. A run whose key is unknown or has no entry runs.
    11. A run whose output locations all hold the entry is up to date.
    12. Otherwise the run is restored.

    Args:
        facts: What is known about the run: its kind and flags, the options in force, and the entry and
            output location states read from the state.

    Returns:
        The action, the reason for it, and the pending run's id for `Reason.PENDING` or the holder's invocation
        for `Reason.CLAIMED`.
    """
    if facts.kind == Kind.SOURCE:
        return Decision(Action.EVALUATE, Reason.SOURCE)
    if facts.claim is not None:
        return Decision(Action.WAIT, Reason.CLAIMED, (facts.claim.invocation,))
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
    if facts.pending is not None:
        return Decision(Action.UNKNOWN, Reason.PENDING, (facts.pending,))
    if facts.modifies is not None:
        return modifies_action(facts.modifies)
    if facts.key is None or facts.entry is None:
        return Decision(Action.RUN, Reason.NO_ENTRY)
    if all(state == LocationState.HOLDS for state in facts.locations):
        return Decision(Action.UP_TO_DATE, Reason.UP_TO_DATE)
    return Decision(Action.RESTORE, Reason.RESTORE)


def modifies_action(state: ModifiesState) -> Decision:
    """Choose what happens to a `@modifies` task from its files and the states recorded for its key.

    A record is one run's *before* and *after* states. The first rule that matches decides:

    1. The files are a record's *after* state: skip, because the change is applied. This wins over a record
       whose *before* state is the same files. When several records have this *after* state, one whose files
       are stored is chosen.
    2. The files are a record's *before* state: restore its *after* state, or run when the files of the *after*
       state are no longer stored.
    3. Each file has the content it has in a record's *before* state or its *after* state, so the files are a mix
       of the two: complete the change by putting the *after* content in place. When the *after* files are no
       longer stored, or the files could be completed to more than one *after* state, stop: running the task
       would apply the change a second time to the files that already have it. `detail` names the files.
    4. Otherwise run.

    Args:
        state: The files as they are now and the records under the run's key.

    Returns:
        The action, the reason and, for the actions that use a record, its id.
    """
    applied = [r for r in state.records if r.after == state.current]
    if applied:
        chosen = next((r for r in applied if r.stored), applied[0])
        return Decision(Action.SKIP, Reason.AFTER_STATE, (chosen.id,))
    for record in state.records:
        if record.before == state.current:
            if record.stored:
                return Decision(Action.RESTORE_AFTER, Reason.BEFORE_STATE, (record.id,))
            return Decision(Action.RUN, Reason.AFTER_EVICTED)
    current = dict(state.current)
    mixes = [r for r in state.records if _is_mix(current, r)]
    if not mixes:
        return Decision(Action.RUN, Reason.NEW_CONTENT)
    if len({r.after for r in mixes}) > 1:
        paths = sorted({p for r in mixes for p in differing(current, dict(r.after))})
        return Decision(Action.STOP, Reason.AMBIGUOUS_STATE, tuple(paths))
    chosen = mixes[0]
    if not chosen.stored:
        return Decision(Action.STOP, Reason.AFTER_EVICTED, tuple(differing(current, dict(chosen.after))))
    return Decision(Action.COMPLETE, Reason.MIXED_STATE, (chosen.id,))


def _is_mix(current: dict[str, str], record: ModifiesRecord) -> bool:
    """Say whether every file has its *before* or its *after* content in a record.

    A file that the state doesn't have counts as having no content.

    Args:
        current: The digest of each file now, by path.
        record: The record.

    Returns:
        True when each path has, now, the digest it has in the record's *before* state or in its *after* state.
    """
    before, after = dict(record.before), dict(record.after)
    return all(current.get(p) in (before.get(p), after.get(p)) for p in before.keys() | after.keys() | current.keys())


def differing(current: Mapping[str, str], target: Mapping[str, str]) -> list[str]:
    """Find the paths whose content now isn't what a state has.

    Args:
        current: The digest of each file now, by path.
        target: The digest each file has in the state to compare with, by path.

    Returns:
        The paths, sorted, that are missing, extra or different now.
    """
    return sorted(p for p in current.keys() | target.keys() if current.get(p) != target.get(p))
