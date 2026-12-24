"""Planning: what the cache allows for each run (wiki Architecture §5).

The planner says, for a run whose dependencies have finished, whether to run it, find it up to date or restore
it. It computes the run's component map and key just before the run would start, which is when the inputs have
to be hashed: another run in the invocation may have changed them before. Hashing goes through the file index,
so unchanged files aren't read again. The facts it gathers from `state` go to `core.decide`, which makes the
decision. `--plan` and `--why` use the same decision, through `Planner.forecast` and `plan_rows`.
"""

import json
import os
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import NamedTuple

from zest.core import decide, ir, keys, locations
from zest.core.encoding import NotEncodable, paths_in
from zest.core.errors import UsageError
from zest.core.graph import Graph, Run
from zest.core.ir import RunId, TaskSpec
from zest.core.resources import Demand
from zest.core.times import duration_text
from zest.exec import protocol
from zest.exec.protocol import ResultEnvelope, WorkItem
from zest.exec.scheduler import Claim, Restore, Start, UpToDate
from zest.frontend import codedigest, globbing
from zest.session.demands import Demands
from zest.session.explain import Explainer
from zest.session.graphing import Evaluation, run_location, run_paths
from zest.session.items import Outputs, WorkItems
from zest.session.loading import Zestfiles, relative
from zest.session.ports import CommandLine, Terminal, rerun_for
from zest.session.workspace import Workspace
from zest.state import claims, entries, facts, hashing, history, live, manifests, modifies, restore, usage


class Phase(StrEnum):
    """The mode `entry_facts` checks output locations in."""

    PLAN = "plan"
    EXECUTE = "execute"


class Content(NamedTuple):
    """What a `Path` stands for as an input.

    That is a file's digest, a directory's listing digest and the digest of each file in it, or nothing when it
    doesn't exist.
    """

    kind: keys.ContentKind
    """Whether the path is missing, a file or a directory."""
    digest: bytes
    """The file's content digest, the digest of the directory's listing, or empty when the path is missing."""
    files: tuple[tuple[str, bytes], ...]
    """The relative name and content digest of each file in a directory; empty for a file or a missing path."""
    watch: tuple | None
    """What the job checks after the run to see whether the path changed meanwhile.

    For a file or a missing path, the path and its stat (None when it is missing). For a directory, the path
    and the listing with each file's stat.
    """


class Prepared(NamedTuple):
    """A run's cache key and everything that was learned while computing it."""

    components: dict[str, bytes]
    """The bytes of each component of the key, by component name."""
    key: bytes
    """The cache key, computed from `components`."""
    listings: dict[str, bytes]
    """The JSON listing behind each content component, by the digest of the component in hex."""
    watch_files: tuple
    """The `(path, stat)` of each input file, which the job checks after the run."""
    watch_dirs: tuple
    """The `(path, listing)` of each input directory, which the job checks after the run."""
    watch_locations: tuple
    """The `(location, manifest identity)` of each output location of a dependency.

    The job checks them after the run.
    """
    skip: tuple[str, ...]
    """The locations left out of the listing of an input directory."""


def check_encodable(spec: ir.TaskSpec, run: Run) -> None:
    """Refuse a run whose keyed value has neither a canonical encoding nor a pickle.

    Nothing would stand for such a value in the key.

    Args:
        spec: The run's task.
        run: The run.

    Raises:
        NotEncodable: a value that counts towards the key can't be encoded.
    """
    for name, enc in run.own:
        if name in run.keyed and enc.tag.startswith("unencodable:") and not enc.data:
            kind = enc.tag.partition(":")[2]
            raise NotEncodable(
                f"`{spec.name}` is cached, but its parameter `{name}` holds a value of type `{kind}` that can't be "
                "part of a cache key: it can't be pickled, or it is the default of a `@parameter` function's argument\n"
                "use a str, number, bool, Path, Enum or a list, tuple, dict or set of those, "
                "define a `@parameter`, or mark the parameter `Unkeyed`"
            )


def _inside(path: str, directory: str) -> bool:
    """Say whether a path is a directory or is inside it.

    Args:
        path: The path to test.
        directory: The directory.

    Returns:
        True when `path` is `directory` or is below it.
    """
    return path == directory or path.startswith(directory + os.sep)


class PlanRow(NamedTuple):
    """What `--plan` says about one task."""

    task: str
    count: str
    """The number of runs, or "?" for a fan-out that waits for a result."""
    outcome: str
    """What a run does: "evaluate", "restored", "run", "unknown", "skip", "complete", "stop", "failed" or "not
    run"."""
    reason: str
    """Why the run does that, in words."""


class Forecast(NamedTuple):
    """What one run would do, as `--plan` and `--why` show it."""

    decision: decide.Decision
    """The decision function's answer for the run, from the facts that are known before anything runs."""
    changes: tuple[str, ...] = ()
    """What differs from the earlier run the inputs were compared with, one phrase for each difference.

    It is set for a run that has to run because no entry matches its key, when history has an earlier run.
    """
    since: str = ""
    """Names the earlier run that `changes` is relative to, such as "since the last run with these parameters"."""
    unchanged: str = ""
    """Says why the run has to run when `changes` is empty and the decision's reason doesn't say enough."""
    last_took: float = 0.0
    """How many seconds the earlier run that `changes` is relative to took. It is 0 when `changes` is empty."""


def cacheable(spec: TaskSpec) -> bool:
    """Say whether a run of the task has a cache key and an entry.

    Args:
        spec: The task.

    Returns:
        False for a source, a task that isn't cached, and an `@always` or `@interactive` task. A task that uses
        `@modifies` is cacheable. Its key leaves out the content of the files its patterns match, and one key has
        an entry for each distinct change its runs made to those files.
    """
    flags = spec.flags
    return bool(
        spec.kind != ir.Kind.SOURCE and flags & ir.Flag.CACHED and not flags & (ir.Flag.ALWAYS | ir.Flag.INTERACTIVE)
    )


class Planner:
    """Decides each run of one graph just before it would start, and builds its work item.

    It gives the scheduler the planner interface (wiki Architecture §7, *Scheduler*).

    `plan`, `known_result` and `_warn_fstrings` check `workspace.exists` on each call instead of once when the
    planner is built. Under `--plan` the planner is built before the first source evaluation creates `.zest/`
    and starts the executor, so the answer can change between calls.
    """

    def __init__(
        self,
        zestfiles: Zestfiles,
        graph: Graph,
        args: CommandLine,
        console: Terminal,
        workspace: Workspace,
        items: WorkItems,
        demands: Demands,
    ) -> None:
        """Prepare to plan the runs of a graph.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph; runs that fan-outs add later are planned too.
            args: The parsed command line, for `--rerun`, `--force` and the pass-through arguments.
            console: Where warnings go.
            workspace: The project's `.zest/`. When it doesn't exist, no run has an entry.
            items: Builds the work items of runs that have to run.
            demands: What each run uses. Share the one the graph growth checks with, so that the functions that
                give amounts run once for each run.
        """
        self.zestfiles = zestfiles
        self.graph = graph
        self.args = args
        self.console = console
        self.workspace = workspace
        self.layout = workspace.layout
        self.index = workspace.index
        self.items = items
        self.demands = demands
        self._code: dict[str, codedigest.CodeInfo] = {}
        self._content: dict[tuple, Content] = {}
        self._writes: dict[str, list[ir.Write]] = {}
        self._prep: dict[RunId, Prepared] = {}  # what `plan` learned making a key, for the runs about to start
        self._clashed: set[str] = set()  # output locations a hash-clash warning was shown for
        self._warned: set[str] = set()  # tasks whose f-string warnings were shown
        self._durations: dict[str, float] = {}  # task id -> typical duration, read once for each task
        self._uncached: tuple[int, frozenset[RunId], frozenset[RunId]] = (-1, frozenset(), frozenset())
        self._observer = live.Observer(self.layout)

    # decisions -------------------------------------------------------------------------------------------

    def _interactive_runs(self) -> tuple[frozenset[RunId], frozenset[RunId]]:
        """Find the interactive runs of the graph and the runs that wait for them.

        Returns:
            The interactive runs, and the runs that depend on one of them directly or through other runs. The
            answer is worked out again after the graph has grown.
        """
        size, interactive, downstream = self._uncached
        if size != len(self.graph.runs):
            interactive = frozenset(r for r in self.graph.order if self.demands.interactive(r))
            downstream = frozenset(self.graph.dependants(interactive))
            self._uncached = (len(self.graph.runs), interactive, downstream)
        return interactive, downstream

    def facts(self, run_id: RunId) -> decide.RunFacts:
        """Collect the facts about a run that don't come from the state, for the decision function.

        A run whose `Interactive` parameter is true has the interactive flag, like an `@interactive` task.

        Args:
            run_id: The run.

        Returns:
            The run's kind and flags, and whether it depends on an interactive run.
        """
        spec = self.zestfiles.specs[self.graph.runs[run_id].task]
        interactive, downstream = self._interactive_runs()
        flags = spec.flags | ir.Flag.INTERACTIVE if run_id in interactive else spec.flags
        return decide.RunFacts(kind=spec.kind, flags=flags, downstream_of_interactive=run_id in downstream)

    def has_key(self, run_id: RunId) -> bool:
        """Say whether a run has a cache key and an entry.

        Args:
            run_id: The run.

        Returns:
            False when the task isn't cacheable (see `cacheable`), when the run is interactive and when it depends
            on an interactive run.
        """
        spec = self.zestfiles.specs[self.graph.runs[run_id].task]
        known = self.facts(run_id)
        return cacheable(spec) and not known.flags & ir.Flag.INTERACTIVE and not known.downstream_of_interactive

    def plan(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope], holding: bool) -> Start | UpToDate | Restore:
        """Decide a run whose dependencies have finished (wiki Architecture §5).

        A run that has no cache key (`cacheable`) or that `--rerun` names has to run, so `plan` answers `Start`
        for those before it asks the decision function, which then chooses between up to date and restore.

        A `@modifies` run that doesn't hold its claims yet is answered with `Start` before anything is read: the
        scheduler takes its claims and asks again.

        Args:
            run_id: The run.
            results: The envelope of each finished run, which holds the results of the run's dependencies.
            holding: Whether the run holds its claims, which the scheduler knows.

        Returns:
            `UpToDate` with the run's envelope when its entry is in place, `Restore` with the job that puts the
            entry's outputs back, and `Start` when the run has to run. The job returns a `Start` instead of
            the envelope when the entry can't be used after all: it was evicted meanwhile, or the `local=`
            copies it needs aren't there, which `Start.replaces_entry` says.

        Raises:
            UsageError: The key of a run can't be built.
        """
        if not self.workspace.exists:
            return Start()
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        if spec.outputs.modifies and not holding:
            return Start()  # the files' state is read once the claims are held (wiki Architecture §6, *Claims*)
        rerun = rerun_for(self.args, spec)
        prep = self.prepare(run_id, results) if self.has_key(run_id) else None
        outputs = self.outputs(run_id)
        found = [p for _, p in outputs.outs] + [p for _, p in outputs.creates]
        read = {location: manifests.read(self.layout, location) for location in found}
        self._warn_clashes(spec, outputs.keyed, read)
        if prep is None:
            return Start()
        self._prep[run_id] = prep
        if rerun:
            return Start()
        if spec.outputs.modifies:
            return self._plan_modifies(run_id, spec, prep, found, outputs.keyed, read)
        entry, states = self.entry_facts(spec, prep.key, found, outputs.keyed, read=read)
        if entry is None:
            return Start()
        key = prep.key.hex()
        name = entries.entry_id(spec.id, key)
        run_facts = self.facts(run_id)._replace(key=prep.key, entry=entry, locations=states)
        if decide.action_for(run_facts).action == decide.Action.UP_TO_DATE:
            if not restore.local_intact(entry, self.index):
                return Start(replaces_entry=True)
            entries.touch(self.layout, spec.id, key)
            self._prep.pop(run_id, None)
            return UpToDate(protocol.cached_envelope(run_id, entry, name))

        def restoring() -> ResultEnvelope | Start:
            """Put the entry's outputs in place.

            Returns:
                The envelope to use as the run's result; a `Start` when the entry can't be used, because it was
                evicted meanwhile (`Start()`) or the `local=` copies it needs aren't there
                (`Start(replaces_entry=True)`).

            Raises:
                UsageError: Restoring would replace or remove a file Zest has no copy of, or a file can't be written.
            """
            stored = entries.read(self.layout, spec.id, key, with_data=True)
            if stored is None:
                return Start()
            if not restore.local_intact(stored, self.index):
                return Start(replaces_entry=True)
            try:
                restore.restore(
                    self.layout,
                    stored,
                    run_id,
                    name,
                    dict(outputs.keyed),
                    self.index,
                    force=self.args.flag("force"),
                )
            except entries.EntryGone:
                return Start()
            except restore.RestoreBlocked as e:
                raise UsageError(_blocked_message(spec.name, e.paths, self.zestfiles.project.cwd)) from e
            except OSError as e:
                raise UsageError(
                    f"`{spec.name}` couldn't be restored from the cache: "
                    f"{f'{e.strerror}: {e.filename}' if e.strerror and e.filename else e}\n"
                    "free the file it names, or run the task again with `--rerun`"
                ) from e
            entries.touch(self.layout, spec.id, key)
            self._prep.pop(run_id, None)
            return protocol.cached_envelope(run_id, stored, name)

        return Restore(restoring)

    def _plan_modifies(
        self,
        run_id: RunId,
        spec: TaskSpec,
        prep: Prepared,
        places: list[str],
        keyed: entries.Values,
        read: Mapping[str, manifests.Manifest | None],
    ) -> Start | UpToDate | Restore:
        """Decide a run of a `@modifies` task from the states recorded under its key (wiki Architecture §6).

        The run's entry holds the files the run left, with its other output locations (`Out`, `@creates`). A run that
        is skipped or restored also puts those other locations right.

        Args:
            run_id: The run.
            spec: The run's task.
            prep: The run's key and what was learned computing it.
            places: The task's output locations other than its `@modifies` files, as absolute paths.
            keyed: The run's keyed parameter values, which the run's entry records.
            read: The manifests already read, by location.

        Returns:
            `UpToDate` when the files and the other output locations already have the change. A skipped run whose
            entry was evicted and that has no other output locations has no return value, so its dependants see
            `None`. `Restore` with the job that puts
            the recorded *after* files, and the other locations, in place. `Start` when the task has to run.

        Raises:
            UsageError: The files are a mix of recorded states that can't be completed safely, a pattern names
                something that can't be listed, or a skipped run's other output locations can't be restored.
        """
        layout = self.layout
        key = prep.key.hex()
        found, state = self._modifies_state(spec, key)
        decision = decide.action_for(self.facts(run_id)._replace(key=prep.key, modifies=state))
        start = self.zestfiles.project.cwd
        if decision.action == decide.Action.STOP:
            raise UsageError(_stop_message(spec.name, decision.reason, list(decision.detail), start))
        if decision.action == decide.Action.RUN:
            return Start()
        chosen = next(r for r in found if r.id == decision.detail[0])
        after_key = modifies.run_key(key, chosen.id, chosen.after_digest)
        name = entries.entry_id(spec.id, after_key)
        skipping = decision.action == decide.Action.SKIP
        completing = decision.action == decide.Action.COMPLETE
        wanted = dict(chosen.after)
        now = dict(state.current)
        changing = decide.differing(now, wanted)

        def skipped_without_entry() -> ResultEnvelope:
            """Answer for a skipped run whose entry isn't in the cache.

            Returns:
                An envelope without a return value, for a task that has no output locations besides its files, or
                whose other output locations are intact on disk.

            Raises:
                UsageError: The task has other output locations, and they aren't intact as the skipped run left them.
            """
            if places and not self.holding(places, name, Phase.EXECUTE, read):
                raise UsageError(_unrestorable_message(spec.name, start, places))
            return ResultEnvelope(run_id, protocol.Status.OK, result_digest=chosen.result, restored=True)

        def gone() -> ResultEnvelope | Start:
            """Answer for an entry that isn't in the cache, or was removed while it was being restored.

            Returns:
                A `Start` for a run whose files are still in their *before* state, and an envelope without a return
                value for a skipped run.

            Raises:
                UsageError: The files of a mixed state can't be completed without the entry, or the other output
                    locations of a skipped run can't be restored.
            """
            if completing:
                raise UsageError(_stop_message(spec.name, decide.Reason.AFTER_EVICTED, changing, start))
            if skipping:
                return skipped_without_entry()
            return Start()

        def others(entry: entries.Entry) -> entries.Entry:
            """Narrow an entry to its output locations besides the `@modifies` files.

            Args:
                entry: The run's entry.

            Returns:
                The entry with only the other locations.
            """
            return entry._replace(outputs=tuple((p, f) for p, f in entry.outputs if p not in wanted))

        if skipping:
            self._prep.pop(run_id, None)
            entry, held = self.entry_facts(spec, bytes.fromhex(after_key), places, keyed, read=read)
            if entry is None:
                return UpToDate(skipped_without_entry())
            if all(h == facts.LocationState.HOLDS for h in held):
                if not restore.local_intact(others(entry), self.index):
                    raise UsageError(_unrestorable_message(spec.name, start, places))
                entries.touch(layout, spec.id, after_key)
                return UpToDate(protocol.cached_envelope(run_id, entry, name))

        def putting_back() -> ResultEnvelope | Start:
            """Put the run's other output locations right, and for a run that isn't skipped its files too.

            Returns:
                The envelope to use as the run's result. A `Start` when the entry isn't in the cache, or its `local=`
                copies aren't there, and the files are still in their *before* state, so the task can run. When the
                entry is evicted for a skipped run with no other output locations, the envelope has no return value.

            Raises:
                UsageError: Putting the files back would replace or remove a file Zest has no copy of, the files
                    that complete a mixed state are no longer stored, the other output locations of a skipped or
                    completed run can't be restored, or a file can't be written.
            """
            stored = facts.lookup_entry(layout, spec.id, spec.full_path, after_key, keyed, with_data=True)
            if stored is None:
                return gone()
            try:
                other = others(stored)
                if not skipping:
                    modifies.check_put_back(
                        stored,
                        now,
                        wanted,
                        self.index,
                        modifies.is_stored(layout, spec.id, key, chosen.id),
                        force=self.args.flag("force"),
                    )
                if other.outputs:
                    if not restore.local_intact(other, self.index):
                        if skipping or completing:
                            raise UsageError(_unrestorable_message(spec.name, start, places))
                        return Start(replaces_entry=True)
                    restore.restore(
                        layout,
                        other,
                        run_id,
                        name,
                        dict(keyed),
                        self.index,
                        force=self.args.flag("force"),
                    )
                if not skipping:
                    modifies.put_back(stored, now, wanted, self.index)
            except entries.EntryGone:
                return gone()
            except restore.RestoreBlocked as e:
                raise UsageError(_blocked_message(spec.name, e.paths, start)) from e
            except OSError as e:
                raise UsageError(
                    f"`{spec.name}` couldn't be restored from the cache: "
                    f"{f'{e.strerror}: {e.filename}' if e.strerror and e.filename else e}\n"
                    "free the file it names, or run the task again with `--rerun`"
                ) from e
            entries.touch(layout, spec.id, after_key)
            self._prep.pop(run_id, None)
            return protocol.cached_envelope(run_id, stored, name)

        return Restore(putting_back)

    def _modifies_state(self, spec: TaskSpec, key: str) -> tuple[list[modifies.Record], decide.ModifiesState]:
        """Read the files a `@modifies` task changes, and the states recorded under its key.

        Args:
            spec: The task.
            key: The hex of the run's cache key.

        Returns:
            The records under the key, and the facts about them that the decision function takes.
        """
        layout = self.layout
        directory = self.zestfiles.files[spec.locator.zestfile].directory
        current = modifies.snapshot(self.index, globbing.files_matching(spec.outputs.modifies, directory))
        found = modifies.read_records(layout, spec.id, key)
        state = decide.ModifiesState(
            modifies.listing(current),
            tuple(
                decide.ModifiesRecord(
                    r.id, r.before, r.after, modifies.run_stored(layout, spec.id, key, r.id, r.after_digest)
                )
                for r in found
            ),
        )
        return found, state

    def forecast(self, known: Mapping[RunId, ResultEnvelope]) -> dict[RunId, Forecast]:
        """Decide every run of the graph before anything runs, for `--plan` and `--why`.

        It asks the decision function the question execution asks, with the facts that are known by now. A run
        whose dependencies would be restored or found up to date has its key computed from their cached results,
        so the cache is consulted for it too. A run that has to run, or whose inputs depend on one that does, is
        decided without a key. The runs go in the order of the graph, so a run is decided after what it needs.

        Args:
            known: The envelopes of the sources evaluated while the graph was built, failed ones included.

        Returns:
            What each run of the graph would do.

        Raises:
            UsageError: The key of a run can't be built.
            NotEncodable: A value that counts towards a cache key can't be encoded.
        """
        results = {run_id: envelope for run_id, envelope in known.items() if envelope.status == protocol.Status.OK}
        explainer = Explainer(self.zestfiles, self.graph, self.layout)
        return {run_id: self._forecast_run(run_id, results, explainer) for run_id in self.graph.order}

    def _forecast_run(self, run_id: RunId, results: dict[RunId, ResultEnvelope], explainer: Explainer) -> Forecast:
        """Decide one run for `forecast`.

        Args:
            run_id: The run.
            results: The envelopes of the runs that are finished or would be restored. A run that would be
                restored or found up to date is added.
            explainer: Compares a run's inputs with the earlier run.

        Returns:
            What the run would do.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        base = self.facts(run_id)._replace(rerun=rerun_for(self.args, spec))
        pending = None if spec.kind == ir.Kind.SOURCE else self._pending(run_id, results)
        wanted = self.wanted(run_id) if self.workspace.exists else []
        held = self._held_by(wanted)
        if pending is not None:
            return Forecast(decide.action_for(base._replace(pending=pending, claim=held)))
        if held is not None:
            return Forecast(decide.action_for(base._replace(claim=held)))
        if not self.has_key(run_id) or base.rerun or not self.workspace.exists:
            return Forecast(decide.action_for(base))
        prep = self.prepare(run_id, results)
        if not wanted:
            held = self._held_by([claims.Wanted(claims.Kind.KEY, prep.key.hex())])
            if held is not None:
                return Forecast(decide.action_for(base._replace(claim=held)))
        outputs = self.outputs(run_id)
        places = [p for _, p in outputs.outs] + [p for _, p in outputs.creates]
        if spec.outputs.modifies:
            return self._forecast_modifies(run_id, spec, base, prep, outputs, places, results, explainer)
        read = {location: manifests.read(self.layout, location) for location in places}
        entry, states = self.entry_facts(spec, prep.key, places, outputs.keyed, Phase.PLAN, read)
        intact = entry is None or restore.local_intact(entry, self.index)
        decision = decide.action_for(base._replace(key=prep.key, entry=entry if intact else None, locations=states))
        if entry is not None and decision.action in (decide.Action.UP_TO_DATE, decide.Action.RESTORE):
            results[run_id] = protocol.cached_envelope(run_id, entry, entries.entry_id(spec.id, prep.key.hex()))
            return Forecast(decision)
        if not intact:
            return Forecast(decision, unchanged="its `local=` copies are missing or changed")
        return self._explain(decision, run_id, spec, prep, explainer, modifies=False)

    def _held_by(self, wanted: list[claims.Wanted]) -> decide.ClaimHolder | None:
        """Find who holds a claim that excludes what a run would claim, without taking anything.

        Args:
            wanted: What the run would claim.

        Returns:
            The holder of the first claim found; None when no other invocation holds one.
        """
        held = claims.holder_of(self.layout, self._observer, wanted) if wanted else None
        return None if held is None else decide.ClaimHolder(held.invocation, held.run)

    def _explain(
        self,
        decision: decide.Decision,
        run_id: RunId,
        spec: TaskSpec,
        prep: Prepared,
        explainer: Explainer,
        modifies: bool,
    ) -> Forecast:
        """Add to the decision of a run that has to run what differs from the earlier run.

        Args:
            decision: The decision function's answer for the run.
            run_id: The run.
            spec: The run's task.
            prep: The run's key and the components it is made of.
            explainer: Compares a run's inputs with the earlier run.
            modifies: Whether the task declares `@modifies` outputs, whose runs have no single entry to be gone.

        Returns:
            The forecast, with the differences when history has an earlier run to compare with.
        """
        compared = explainer.earlier(run_id)
        if compared is None:
            return Forecast(decision)
        found = tuple(explainer.changes(run_id, compared, prep.components, prep.listings))
        since = (
            "since the last run with these parameters"
            if compared.same
            else f"compared with the last run of `{spec.name}`, which had other parameters"
        )
        if found:
            return Forecast(decision, found, since, last_took=compared.record.duration)
        if modifies:
            return Forecast(decision)
        if compared.record.outcome == history.Outcome.FAILED and compared.same:
            return Forecast(decision, unchanged="the last run with these parameters failed")
        return Forecast(decision, unchanged="its cache entry is gone" if compared.same else "")

    def _pending(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope]) -> RunId | None:
        """Find a run that has to finish before the inputs of a run are known.

        Args:
            run_id: The run.
            results: The envelopes of the runs that are finished or would be restored.

        Returns:
            The first producer without an envelope, or the first producer a fan-out waits for; None when every
            input is known.
        """
        for edge in self.graph.edges.get(run_id, ()):
            if edge.node is not None:
                return self.graph.deferred[edge.node].awaiting[0][1]
            for producer in edge.producers:
                if producer not in results:
                    return producer
        return None

    def _forecast_modifies(
        self,
        run_id: RunId,
        spec: TaskSpec,
        base: decide.RunFacts,
        prep: Prepared,
        outputs: Outputs,
        places: list[str],
        results: dict[RunId, ResultEnvelope],
        explainer: Explainer,
    ) -> Forecast:
        """Decide a run of a `@modifies` task for `forecast`.

        A run that execution would stop with an error shows as stopped: a skipped or completed run whose entry is
        gone, or whose other output locations can't be put back.

        Args:
            run_id: The run.
            spec: The run's task.
            base: The facts about the run that don't come from the state.
            prep: The run's key and what was learned computing it.
            outputs: The run's output locations.
            places: The task's output locations other than its `@modifies` files, as absolute paths.
            results: The envelopes of the runs that are finished or would be restored. A run that would be skipped
                or have its recorded state put in place is added.
            explainer: Compares a run's inputs with the earlier run.

        Returns:
            What the run would do.
        """
        key = prep.key.hex()
        found, state = self._modifies_state(spec, key)
        decision = decide.action_for(base._replace(key=prep.key, modifies=state))
        if decision.action == decide.Action.RUN:
            return self._explain(decision, run_id, spec, prep, explainer, modifies=True)
        if decision.action in (decide.Action.RESTORE_AFTER, decide.Action.SKIP, decide.Action.COMPLETE):
            chosen = next(r for r in found if r.id == decision.detail[0])
            after_key = modifies.run_key(key, chosen.id, chosen.after_digest)
            entry = facts.lookup_entry(self.layout, spec.id, spec.full_path, after_key, outputs.keyed)
            start = self.zestfiles.project.cwd
            wanted = dict(chosen.after)
            if entry is None and decision.action == decide.Action.COMPLETE:
                changing = decide.differing(dict(state.current), wanted)
                message = _stop_message(spec.name, decide.Reason.AFTER_EVICTED, changing, start)
                return Forecast(
                    decide.Decision(decide.Action.STOP, decide.Reason.AFTER_EVICTED, tuple(changing)),
                    unchanged=message.partition("\n")[0],
                )
            if entry is None and decision.action == decide.Action.RESTORE_AFTER:
                return self._explain(
                    decide.Decision(decide.Action.RUN, decide.Reason.NO_ENTRY),
                    run_id,
                    spec,
                    prep,
                    explainer,
                    modifies=True,
                )
            if decision.action != decide.Action.RESTORE_AFTER and places:
                other = (
                    None
                    if entry is None
                    else entry._replace(outputs=tuple(o for o in entry.outputs if o[0] not in wanted))
                )
                if (
                    other is None and not self.holding(places, entries.entry_id(spec.id, after_key), Phase.EXECUTE)
                ) or (other is not None and other.outputs and not restore.local_intact(other, self.index)):
                    message = _unrestorable_message(spec.name, start, places)
                    return Forecast(
                        decide.Decision(decide.Action.STOP, decide.Reason.AFTER_EVICTED),
                        unchanged=message.partition("\n")[0],
                    )
            results[run_id] = (
                protocol.cached_envelope(run_id, entry, entries.entry_id(spec.id, after_key))
                if entry is not None
                else ResultEnvelope(run_id, protocol.Status.OK, result_digest=chosen.result, restored=True)
            )
        return Forecast(decision)

    def wanted(self, run_id: RunId) -> list[claims.Wanted]:
        """Find what a run writes, which it has to claim.

        That is its output directories, `@creates` paths and `@modifies` files.

        A `@modifies` pattern is claimed as the pattern, because the files it matches aren't listed before the run's
        claims are held. A `@modifies` name without a wildcard is a path.

        Args:
            run_id: The run.

        Returns:
            What to claim; empty for a source and for a run that writes nothing.

        Raises:
            UsageError: A `@creates` path or an output template names a value the task doesn't have.
        """
        spec = self.zestfiles.specs[self.graph.runs[run_id].task]
        if spec.kind == ir.Kind.SOURCE:
            return []
        outputs = self.outputs(run_id)
        found = [claims.Wanted(claims.Kind.PATH, path) for _, path in (*outputs.outs, *outputs.creates)]
        directory = self.zestfiles.files[spec.locator.zestfile].directory
        for pattern in spec.outputs.modifies:
            kind = claims.Kind.PATTERN if globbing.is_glob(pattern) else claims.Kind.PATH
            found.append(claims.Wanted(kind, os.path.normpath(os.path.join(directory, pattern))))
        return found

    def claim(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope]) -> Claim | None:
        """Find what a run that is about to start or be restored has to claim.

        A run claims the places it writes. A cached run that writes nothing claims its cache key, which `plan`
        computed just before.

        Args:
            run_id: The run.
            results: The envelope of each finished run.

        Returns:
            How to take and give back the claims; None when the run writes nothing and has no key to protect.

        Raises:
            UsageError: The places the run writes can't be worked out.
        """
        if not self.workspace.exists:
            return None
        wanted = self.wanted(run_id)
        prep = self._prep.get(run_id)
        if not wanted:
            if prep is None:
                return None
            wanted = [claims.Wanted(claims.Kind.KEY, prep.key.hex())]
        run = self.graph.runs[run_id]
        keyed = run.keyed
        values = tuple((name, enc.text, name in keyed) for name, enc in run.assignment)
        holder = claims.Holder(
            self.workspace.id,
            run_id,
            self.items.log_path(run_id),
            values,
            live.identity(self.workspace.id),
            run.task,
            self.has_key(run_id) and not rerun_for(self.args, self.zestfiles.specs[run.task]),
        )

        def take(previous: Sequence[claims.Previous]) -> claims.Taken | claims.Held:
            """Take the run's claims, or find who holds one.

            Args:
                previous: The dead holders an earlier attempt took claims over from.
            """
            return claims.take(self.layout, self._observer, wanted, holder, previous)

        def release(refs: Sequence[claims.ClaimRef]) -> None:
            """Give the run's claims back, and remove the run's heartbeat that its job may have left behind."""
            beat = os.path.join(self.layout.live, f"{self.workspace.id}.{run_id}")
            kept = claims.taken_over(self.layout, refs)
            claims.release(self.layout, refs)
            if not kept:
                live.unregister(beat)

        def release_unstarted(refs: Sequence[claims.ClaimRef]) -> None:
            """Give back the claims that still name this invocation."""
            claims.release(self.layout, refs, unstarted_only=True)

        return Claim(take, release, release_unstarted)

    def demand(self, run_id: RunId) -> Demand:
        """Find what a run uses.

        Args:
            run_id: The run.

        Returns:
            The amount of each resource the run uses, and the limits of the pools it draws from.

        Raises:
            UsageError: A function that gives an amount fails.
        """
        return self.demands.of(run_id)

    def typical_duration(self, run_id: RunId) -> float:
        """Find how long a run of the same task usually takes.

        Args:
            run_id: The run.

        Returns:
            The seconds from the task's totals; 0 when `.zest/` doesn't exist or has no totals for the task.
        """
        task_id = self.zestfiles.specs[self.graph.runs[run_id].task].id
        if task_id not in self._durations:
            self._durations[task_id] = usage.typical_duration(self.layout, task_id) if self.workspace.exists else 0.0
        return self._durations[task_id]

    def item(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope], start: Start) -> WorkItem:
        """Build the work item for a run that has to run.

        Args:
            run_id: The run.
            results: The envelope of each finished run, which holds the results of the run's dependencies.
            start: The answer that said the run has to run, which says whether the run replaces its entry.

        Returns:
            The work item. A run that has a cache key carries it, with the facts the job checks after the run.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        item = self.items.item(run_id, results, self.outputs(run_id))._replace(claims=start.claims)
        prep = self._prep.pop(run_id, None)
        self._warn_fstrings(spec)
        if prep is None:
            return item
        for digest, data in prep.listings.items():
            history.store_listing(self.layout, digest, data)
        return item._replace(
            cached=True,
            replace=rerun_for(self.args, spec) or start.replaces_entry,
            key=prep.key.hex(),
            components=tuple(sorted(prep.components.items())),
            listings=tuple(prep.listings),
            watch_files=prep.watch_files,
            watch_dirs=prep.watch_dirs,
            watch_locations=prep.watch_locations,
            skip=prep.skip,
        )

    def known_result(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope]) -> ResultEnvelope | None:
        """Find the result of a cached run that needs nothing but the sources in `results`.

        A fan-out over it can then be expanded before anything runs.

        Args:
            run_id: The run.
            results: The envelopes of the sources evaluated so far.

        Returns:
            The envelope of the run's entry, or None when it isn't known: the run isn't cached, `--rerun`
            applies, it waits for something other than the sources in `results`, or no entry exists.
        """
        spec = self.zestfiles.specs[self.graph.runs[run_id].task]
        if not self.workspace.exists or not self.has_key(run_id) or spec.outputs.modifies or rerun_for(self.args, spec):
            return None
        for edge in self.graph.edges.get(run_id, ()):
            if edge.node is not None or any(
                p not in results or results[p].status != protocol.Status.OK for p in edge.producers
            ):
                return None
        key = self.prepare(run_id, results).key.hex()
        entry = facts.lookup_entry(self.layout, spec.id, spec.full_path, key, self.outputs(run_id).keyed)
        if entry is None:
            return None
        return protocol.cached_envelope(run_id, entry, entries.entry_id(spec.id, key))

    def refuse_unusable(self) -> None:
        """Convert and pickle the values of every run that is known.

        Refuses a cached run whose keyed value can't be encoded, so that anything that can be refused is refused
        before the first run starts.

        Raises:
            UsageError: A value fixed by a link can't be pickled.
            NotEncodable: A value that counts towards a cache key can't be encoded.
        """
        for run_id in self.graph.order:
            self.items.values(run_id)
            spec = self.zestfiles.specs[self.graph.runs[run_id].task]
            if cacheable(spec):
                check_encodable(spec, self.graph.runs[run_id])

    def outputs(self, run_id: RunId) -> Outputs:
        """Find where a run writes.

        That is its output directories, its `@creates` paths and the values behind the hash of each location.

        Args:
            run_id: The run.

        Returns:
            The run's outputs.

        Raises:
            UsageError: A `@creates` path or an output template names a value the task doesn't have.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        outs = tuple(
            (s.name, run_location(self.zestfiles, self.graph, run_id)) for s in spec.params if s.role == ir.Role.OUT
        )
        made = run_paths(self.zestfiles, self.graph, [run_id], False)[0].writes if spec.kind != ir.Kind.SOURCE else ()
        creates = tuple(
            (template, w.path)
            for template, w in zip(
                spec.outputs.creates, (w for w in made if w.kind == ir.WriteKind.CREATES), strict=True
            )
        )
        out_template = next(
            (s.default.text for s in spec.params if s.role == ir.Role.OUT and s.default is not None), None
        )
        keyed = tuple(
            (path, _values_behind(run, template))
            for template, path in [(out_template, p) for _, p in outs] + list(creates)
        )
        return Outputs(outs, creates, keyed)

    def _warn_clashes(self, spec: TaskSpec, keyed: tuple, read: dict) -> None:
        """Warn once for each output location whose manifest was written for other values than this run's.

        Two sets of values then share one location's hash (wiki Architecture §6).

        Args:
            spec: The run's task.
            keyed: For each of the run's output locations, the values its hash depends on.
            read: The manifest of each location, None for a location that has none.
        """
        for location, behind in keyed:
            if location in self._clashed or not manifests.clashes(read.get(location), behind):
                continue
            self._clashed.add(location)
            self.console.warning(
                f"`{spec.name}` uses `{relative(location, self.zestfiles.project.cwd)}`, which was last written for "
                "different values, so two sets of values share one location (a hash clash)\n"
                "name the values that tell the runs apart in the output directory template"
            )

    def _warn_fstrings(self, spec: TaskSpec) -> None:
        """Warn once for each task that runs code passing an f-string with values to `sh` (wiki Architecture §2).

        Args:
            spec: The task.
        """
        if spec.id in self._warned or not self.workspace.exists:
            return
        self._warned.add(spec.id)
        for path, line in self.code_info(spec).fstrings:
            where = f"{relative(path, self.zestfiles.project.cwd)}:{line}"
            self.console.warning(
                f"`{spec.name}` runs code that passes an f-string with values in it to `sh` ({where}). "
                'The values aren\'t quoted; use a t-string instead, as in sh(t"tool {value}")'
            )

    # inputs ----------------------------------------------------------------------------------------------

    def writes(self, run_id: str) -> list[ir.Write]:
        """Find the places a run writes, remembering them for the next call.

        Args:
            run_id: The run.

        Returns:
            Its output directory, `@creates` paths and the files its `@modifies` patterns match, as absolute paths.
        """
        modifying = bool(self.zestfiles.specs[self.graph.runs[run_id].task].outputs.modifies)
        if run_id not in self._writes or modifying:  # the files a `@modifies` pattern matches change as runs finish
            found = run_paths(self.zestfiles, self.graph, [run_id], False)
            self._writes[run_id] = list(found[0].writes) if found else []
        return self._writes[run_id]

    def forget(self, run_id: str) -> None:
        """Drop the remembered content of every path that a finished run wrote, or that holds what it wrote.

        Args:
            run_id: The finished run.
        """
        written = [w.path for w in self.writes(run_id)]
        if not written:
            return
        for key in [k for k in self._content if any(_inside(w, k[0]) or _inside(k[0], w) for w in written)]:
            del self._content[key]

    def code_info(self, spec: ir.TaskSpec) -> codedigest.CodeInfo:
        """Find the code digest of a task and the f-strings its code passes to `sh`, remembering it for the next call.

        Args:
            spec: The task.

        Returns:
            The digest of the task's code and what it calls, and the f-strings found in it.
        """
        key = spec.table_key
        if key not in self._code:
            callbacks = self.zestfiles.callbacks
            loaded, decl = callbacks.tasks[key]
            extra = [s.shared.decl.fn.__name__ for s in callbacks.slots.get(key, {}).values() if s.shared is not None]
            if decl.fingerprint is not None:
                extra.append(decl.fingerprint.__name__)
            owned = decl.owner is not None
            self._code[key] = codedigest.task_code(
                self.layout,
                decl.fn,
                loaded.path if owned else None,
                loaded.source if owned else None,
                extra,
                plugin=not owned,
            )
        return self._code[key]

    def content(self, path: str, skip: tuple[str, ...]) -> Content:
        """Find what a `Path` that a run was given stands for as an input, remembering it for the next call.

        Args:
            path: The file or directory.
            skip: Locations to leave out of a directory's listing.

        Returns:
            The digest of a file, or of the sorted list of every file below a directory with each file's
            relative name and digest.
        """
        inside = tuple(sorted(s for s in skip if _inside(s, path)))
        memo = (path, inside)
        found = self._content.get(memo)
        if found is None:
            found = self._content[memo] = self._hash(path, inside)
        return found

    def _hash(self, path: str, skip: tuple[str, ...]) -> Content:
        """Compute what a path stands for, without the memo.

        Args:
            path: The file or directory.
            skip: Locations to leave out of a directory's listing.

        Returns:
            The content, with the stats to watch for changes after the run.
        """
        try:
            info = os.stat(path)
        except OSError:
            return Content(keys.ContentKind.MISSING, b"", (), (path, None))
        if not os.path.isdir(path):
            digest = self.index.digest(path, info)
            return Content(keys.ContentKind.FILE, digest, (), (path, hashing.stat_key(info)))
        listing = hashing.walk_tree(path, {*skip, self.layout.zest})
        per_file = {f.rel: self.index.digest(f.path, f.stat) for f in listing}
        digest = hashing.tree_digest(listing, lambda f: per_file[f.rel])
        return Content(
            keys.ContentKind.DIR, digest, tuple(per_file.items()), (path, tuple((f.rel, f.stat) for f in listing))
        )

    # keys ------------------------------------------------------------------------------------------------

    def prepare(self, run_id: str, results: Mapping[str, ResultEnvelope]) -> Prepared:
        """Compute the component map and key of a run whose dependencies have finished.

        Also returns the listings behind its content components and what the job checks after the run.

        Args:
            run_id: The run.
            results: The envelope of each finished run, which holds the results of the run's dependencies.

        Returns:
            The run's key and what was learned computing it.

        Raises:
            NotEncodable: A value that counts towards the key can't be encoded.
        """
        graph = self.graph
        run = graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        check_encodable(spec, run)
        comps: dict[str, bytes] = {
            "task": spec.full_path.encode(),
            "key-format": str(keys.FORMAT).encode(),
            "code": self.code_info(spec).digest,
            "version": (spec.version or "").encode(),
        }
        for name, enc in run.own:
            if name in run.keyed:
                comps[f"param:{name}"] = enc.data
        if self.args.passthrough and any(s.role == ir.Role.ARGS for s in spec.params):
            comps["args"] = hashing.frame(*(a.encode("utf-8", "surrogateescape") for a in self.args.passthrough))
        if spec.outputs.local:
            # An entry holds no content for these files, so another policy needs another entry.
            comps["local"] = hashing.frame(*(str(x).encode() for x in sorted(spec.outputs.local)))
        writes = self.writes(run_id)
        starts: dict[str, list[str]] = {}
        directory = self.zestfiles.files[spec.locator.zestfile].directory
        for pattern in spec.outputs.modifies:
            starts.setdefault(locations.modifies_start(directory, pattern), []).append(pattern)
        for start, patterns in starts.items():
            comps[f"location:modifies:{start}"] = hashing.frame(*(p.encode() for p in patterns))
        for w in writes:
            if w.kind == ir.WriteKind.OUT:
                comps["location:out"] = w.path.encode()
            elif w.kind == ir.WriteKind.CREATES:
                comps[f"location:creates:{w.path}"] = w.path.encode()
        skip = (self.layout.zest, *(w.path for w in writes))

        groups: dict[str, list[str]] = {}
        for name, enc in run.own:
            if name in run.keyed:
                found = paths_in(enc)
                if found:
                    groups.setdefault(name, []).extend(found)
        watch_locations = []
        for index, edge in enumerate(graph.edges.get(run_id, ())):
            label = edge.param if edge.param is not None else f"#{index}"
            parts = []
            for i, producer in enumerate(edge.producers):
                made = results[producer]
                point = hashing.frame(*(e.data for e in edge.points[i])) if edge.swept else b""
                parts.append(hashing.frame(point, made.result_digest or b""))
                produced = self.writes(producer)
                for path in made.paths:
                    if not any(_inside(path, w.path) for w in produced):
                        groups.setdefault(label, []).append(path)
                for w in produced:
                    manifest = manifests.read(self.layout, w.path)
                    if manifest is not None and manifest.state == manifests.ManifestState.WRITTEN:
                        watch_locations.append((w.path, manifest.identity))
            comps[f"result:{label}"] = keys.combine(parts)
        listings: dict[str, bytes] = {}
        watch_files: list[tuple] = []
        watch_dirs: list[tuple] = []
        for label, paths in groups.items():
            digests = []
            shown = []
            for path in dict.fromkeys(paths):
                c = self.content(path, skip)
                digests.append(hashing.frame(path.encode("utf-8", "surrogateescape"), c.kind.encode(), c.digest))
                shown.append([path, c.kind, c.digest.hex(), [[rel, d.hex()] for rel, d in c.files]])
                if c.watch is not None:
                    (watch_dirs if c.kind == keys.ContentKind.DIR else watch_files).append(c.watch)
            digest = keys.combine(digests)
            comps[f"content:{label}"] = digest
            listings[digest.hex()] = json.dumps(shown).encode()
        return Prepared(
            comps,
            keys.key(comps),
            listings,
            tuple(watch_files),
            tuple(watch_dirs),
            tuple(dict.fromkeys(watch_locations)),
            skip,
        )

    # facts -----------------------------------------------------------------------------------------------

    def holding(
        self,
        locations: list[str],
        entry: str,
        phase: Phase,
        read: Mapping[str, manifests.Manifest | None] | None = None,
    ) -> bool:
        """Say whether every output location of a run is intact as the entry's run left it.

        This is how a skipped `@modifies` run whose entry was evicted is checked. The files on disk are the only
        copy of its other output locations.

        Args:
            locations: The run's output locations, as absolute paths.
            entry: The name of the run's entry, which the locations' manifests name when the run wrote them.
            phase: `Phase.PLAN` checks a location by its manifest alone; `Phase.EXECUTE` checks every file's stat.
            read: Manifests already read, by location, with None for a location that has none.

        Returns:
            True when every location holds the entry's files.
        """
        states = facts.location_states(self.layout, locations, entry, phase != Phase.PLAN, read)
        return all(state == facts.LocationState.HOLDS for state in states)

    def entry_facts(
        self,
        spec: ir.TaskSpec,
        key: bytes,
        locations: list[str],
        keyed: entries.Values,
        phase: Phase = Phase.EXECUTE,
        read: Mapping[str, manifests.Manifest | None] | None = None,
    ) -> tuple[entries.Entry | None, tuple[str, ...]]:
        """Look up the cache entry for a run's key, and say whether its output locations hold that entry.

        The decision function needs both to tell "up to date" from "restore" (wiki Architecture §5).

        Args:
            spec: The task.
            key: The run's cache key.
            locations: The run's output locations, as absolute paths.
            keyed: The run's keyed parameter values.
            phase: `Phase.PLAN` checks a location by its manifest alone; `Phase.EXECUTE` checks every
                file's stat.
            read: Manifests already read, by location, with None for a location that has none. These aren't
                read again.

        Returns:
            The entry, without its inline file data, or None when there is no entry for this task and these
            values, and the state of each output location against the entry (empty when there is no entry).
        """
        layout = self.layout
        entry = facts.lookup_entry(layout, spec.id, spec.full_path, key.hex(), keyed)
        if entry is None:
            return None, ()
        name = entries.entry_id(spec.id, key.hex())
        return entry, facts.location_states(layout, locations, name, phase != Phase.PLAN, read)


def _values_behind(run: Run, template: str | None) -> tuple[tuple[str, str, str], ...]:
    """Find the (name, tag, text) of the values that the location `template` gives a run depends on.

    Args:
        run: The run.
        template: The output location template, or None when the run has the default location.

    Returns:
        The values, in the order of the run's assignment.
    """
    names = set(locations.values_behind(template, (n for n, _ in run.assignment), run.keyed))
    return tuple((n, e.tag, e.text) for n, e in run.assignment if n in names)


def _blocked_message(task: str, paths: list[str], start: str) -> str:
    """Word the error for a restore that would replace or remove files Zest has no copy of.

    Args:
        task: The name of the task whose run is restored.
        paths: The files the restore would replace or remove.
        start: The directory the file names are shown relative to.

    Returns:
        The message, which lists up to three files and says what the user can do.
    """
    shown = ", ".join(f"`{relative(p, start)}`" for p in paths[:3])
    if len(paths) > 3:
        shown += f" and {len(paths) - 3} more"
    them = "them" if len(paths) > 1 else "it"
    return (
        f"`{task}` can't be restored from the cache without replacing or removing {shown}, which Zest has no "
        f"copy of\ndelete {them}, or run the task again with `--force` to replace or remove {them}"
    )


def _stop_message(task: str, reason: decide.Reason, paths: list[str], start: str) -> str:
    """Word the error for a `@modifies` task whose files can't be put right without applying its change twice.

    Args:
        task: The name of the task.
        reason: `Reason.AFTER_EVICTED` when the files that complete the change are no longer stored, otherwise
            `Reason.AMBIGUOUS_STATE`.
        paths: The files that differ from the state the change would complete.
        start: The directory the file names are shown relative to.

    Returns:
        The message, which names up to three files and says what the user can do.
    """
    shown = ", ".join(f"`{relative(p, start)}`" for p in paths[:3])
    if len(paths) > 3:
        shown += f" and {len(paths) - 3} more"
    if reason == decide.Reason.AMBIGUOUS_STATE:
        what = (
            f"the files of `{task}` are a mix of states it recorded that could be completed in more than one way, "
            f"and {shown} differ between them"
        )
    else:
        what = (
            f"`{task}` has changed some of its files already, but the files that complete the change ({shown}) "
            "are no longer in the cache"
        )
    return (
        f"{what}, so running it would apply its change twice to the files that already have it\n"
        "restore the files to their content before the change, or run the task again with `--rerun`"
    )


def _unrestorable_message(task: str, start: str, places: list[str]) -> str:
    """Word the error for a `@modifies` task whose other outputs can't be restored although its files have its change.

    Args:
        task: The name of the task.
        start: The directory the file names are shown relative to.
        places: The task's output locations besides its `@modifies` files, as absolute paths.

    Returns:
        The message, which names up to three of the locations and says what the user can do.
    """
    shown = ", ".join(f"`{relative(p, start)}`" for p in places[:3])
    if len(places) > 3:
        shown += f" and {len(places) - 3} more"
    return (
        f"`{task}` has already changed its files, but its other outputs ({shown}) can't be put back: "
        "the copies Zest keeps of them are missing, so running it would apply its change twice\n"
        "revert the files to their state before the first run and run the task again, or run it with `--rerun`"
    )


_REASONS: dict[decide.Reason, str] = {
    decide.Reason.SOURCE: "evaluated on every invocation",
    decide.Reason.INTERACTIVE: "interactive",
    decide.Reason.DOWNSTREAM_OF_INTERACTIVE: "downstream of an interactive run",
    decide.Reason.RERUN: "--rerun",
    decide.Reason.ALWAYS: "always runs",
    decide.Reason.NOT_CACHED: "not cached",
    decide.Reason.NO_ENTRY: "no entry yet",
    decide.Reason.UP_TO_DATE: "up to date: its outputs are in place",
    decide.Reason.RESTORE: "its outputs are missing or changed, so they are put back from the cache",
    decide.Reason.NEW_CONTENT: "its files have content it hasn't seen",
    decide.Reason.BEFORE_STATE: "its files are in a state it changed before",
    decide.Reason.AFTER_STATE: "its files already have its change",
    decide.Reason.MIXED_STATE: "some of its files have its change",
    decide.Reason.AFTER_EVICTED: "the files that hold its change were removed from the cache",
    decide.Reason.AMBIGUOUS_STATE: "its files could be completed in more than one way",
}

_OUTCOMES: dict[decide.Action, str] = {
    decide.Action.UP_TO_DATE: "restored",
    decide.Action.RESTORE: "restored",
    decide.Action.RESTORE_AFTER: "restored",
}
"""The word `--plan` shows for an action, where it isn't the action's own value. A run whose outputs are in place
and a run whose outputs are put back both show as restored, which is what the run reports."""

_URGENCY = (
    decide.Action.STOP,
    decide.Action.RUN,
    decide.Action.WAIT,
    decide.Action.UNKNOWN,
    decide.Action.COMPLETE,
    decide.Action.RESTORE,
    decide.Action.RESTORE_AFTER,
    decide.Action.SKIP,
    decide.Action.UP_TO_DATE,
    decide.Action.EVALUATE,
)
"""The actions from the one that matters most to the user to the one that matters least. A task whose runs differ
shows the first of these that any run has."""

SUMMARY_CHANGES = 3
"""How many differences the reason of a `--plan` row names; `--why` names all of them."""


def _reason(forecast: Forecast, graph: Graph, specs: Mapping[str, TaskSpec], limit: int | None) -> str:
    """Word the text `--plan` shows for why a run got its decision.

    `Reason.PENDING` is worded from the pending run's task name. A run that has to run because no entry matches its
    key is worded from what differs from the earlier run, when history has one. Every other reason is worded from
    `_REASONS`, which leaves out `Reason.PENDING`.

    Args:
        forecast: What the run would do.
        graph: The graph holding the runs, used to find the pending run's task.
        specs: The task specs by id, used to find the pending task's name.
        limit: How many differences to name; None for all of them.

    Returns:
        The reason as one phrase.
    """
    decision = forecast.decision
    if decision.reason == decide.Reason.CLAIMED:
        holder = decision.detail[0]
        return (
            f"invocation {holder} holds what it would write"
            if holder
            else "another invocation holds what it would write"
        )
    if decision.reason == decide.Reason.PENDING:
        name = specs[graph.runs[decision.detail[0]].task].name
        return f"its inputs depend on `{name}`, which hasn't run yet"
    if forecast.changes:
        shown = forecast.changes if limit is None else forecast.changes[:limit]
        more = len(forecast.changes) - len(shown)
        text = "; ".join(shown) + (f"; and {more} more" if more else "")
        took = f" (last took {duration_text(forecast.last_took)})" if forecast.last_took > 0 else ""
        return f"{text} {forecast.since}{took}"
    return forecast.unchanged or _REASONS[decision.reason]


def _combine(
    forecasts: Sequence[Forecast], graph: Graph, specs: Mapping[str, TaskSpec], limit: int | None
) -> tuple[str, str]:
    """Say what a task would do, from what each of its runs would do.

    Args:
        forecasts: What each run of the task would do; one or more.
        graph: The graph holding the runs.
        specs: The task specs by id.
        limit: How many differences a reason names; None for all of them.

    Returns:
        The outcome and the reason. When the runs differ, the outcome is that of the run whose action matters
        most (`_URGENCY`), and the reason says how many runs that is.
    """
    top = min(forecasts, key=lambda f: _URGENCY.index(f.decision.action))
    same = [f for f in forecasts if f.decision.action == top.decision.action]
    reason = _reason(top, graph, specs, limit)
    if len(same) < len(forecasts):
        reason = f"{len(same)} of {len(forecasts)} runs: {reason}"
    return _OUTCOMES.get(top.decision.action, top.decision.action), reason


def plan_rows(
    zestfiles: Zestfiles,
    graph: Graph,
    evaluation: Evaluation,
    forecasts: Mapping[RunId, Forecast],
    limit: int | None,
) -> list[PlanRow]:
    """Work out what a run would do, for each task in the graph, in the order its first run is needed.

    A fan-out that waits for a result is listed before the run that consumes it, with a count of "?". Sources
    that failed while the graph was built are listed as failed, and what depends on them as not run.

    Args:
        zestfiles: The loaded Zestfiles.
        graph: The graph of runs, expanded as far as the sources evaluated for it allow.
        evaluation: The sources evaluated while the graph was built, and the requested tasks left out
            because a source they sweep over failed.
        forecasts: What each run of the graph would do, as `Planner.forecast` gives it.
        limit: How many differences a reason names; None for all of them.

    Returns:
        One row for each task.
    """
    specs = zestfiles.specs
    order: dict[str, list] = {}
    waiting: set[str] = set()
    broken = {r: e for r, e in evaluation.results.items() if e.status != protocol.Status.OK and r in graph.runs}
    names = {
        r: f"{'source' if specs[graph.runs[r].task].kind == ir.Kind.SOURCE else 'task'} {specs[graph.runs[r].task].name}"
        for r in broken
    }
    blocked: dict[str, str] = {}  # run -> what it waits for that failed
    blocked_tasks: dict[str, str] = {}  # task of a deferred fan-out -> the same
    changed = True
    while changed:  # a run added by expansion can come after the runs that wait for it
        changed = False
        for run_id in graph.order:
            if run_id in blocked or run_id in broken:
                continue
            for edge in graph.edges.get(run_id, ()):
                producers = list(edge.producers)
                if edge.node is not None:
                    producers.extend(p for _, p in graph.deferred[edge.node].awaiting)
                hit = next((p for p in producers if p in broken or p in blocked), None)
                if hit is not None:
                    blocked[run_id] = names.get(hit) or blocked[hit]
                    if edge.node is not None:
                        blocked_tasks[graph.deferred[edge.node].task] = blocked[run_id]
                    changed = True
                    break
    awaited: dict[str, str] = {}  # task of a deferred fan-out -> a run it waits for
    for run_id in graph.order:
        for edge in graph.edges.get(run_id, ()):
            if edge.node is not None:
                node = graph.deferred[edge.node]
                order.setdefault(node.task, [])
                waiting.add(node.task)
                awaited.setdefault(node.task, node.awaiting[0][1])
        order.setdefault(graph.runs[run_id].task, []).append(run_id)
    rows = []
    for tid, runs in order.items():
        spec = specs[tid]
        failures = [broken[r] for r in runs if r in broken]
        if failures:
            error = failures[0].error
            reason = error.message.splitlines()[0] if error and error.type == "FanOutFailed" else "evaluation failed"
            rows.append(PlanRow(spec.name, str(len(runs)), "failed", reason))
            continue
        culprit = blocked_tasks.get(tid) or next((blocked[r] for r in runs if r in blocked), None)
        if culprit is not None:
            rows.append(PlanRow(spec.name, "?" if tid in waiting else str(len(runs)), "not run", f"{culprit} failed"))
            continue
        decided = [forecasts[r] for r in runs]
        if tid in waiting:
            # Runs of the task that fan-outs haven't added yet wait for the producer of the fan-out.
            decided.append(_static(spec, awaited[tid]))
        count = "?" if tid in waiting else str(len(runs))
        outcome, reason = _combine(decided, graph, specs, limit)
        rows.append(PlanRow(spec.name, count, outcome, reason))
    shown = {row.task for row in rows}
    for name, source in evaluation.dropped:
        if source not in shown:
            rows.append(PlanRow(source, "1", "failed", "evaluation failed"))
            shown.add(source)
        rows.append(PlanRow(name, "?", "not run", f"source {source} failed"))
    return rows


def _static(spec: TaskSpec, pending: RunId | None) -> Forecast:
    """Decide a run from its kind and flags and whether it waits for another run, with no facts from the state.

    Args:
        spec: The run's task.
        pending: A run it waits for; None when it waits for none.

    Returns:
        What the run would do.
    """
    return Forecast(decide.action_for(decide.RunFacts(kind=spec.kind, flags=spec.flags, pending=pending)))
