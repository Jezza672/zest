"""The scheduler: an event loop on the invoker's main thread (wiki Architecture §7).

Its events are a run becoming ready, a run finishing, and a deferred fan-out expanding. A run is ready when
the runs it depends on have finished. Ready runs start longest-chain first: the order is by the typical
duration of the work still behind a run, then by their order in the graph. Just before a run starts, the planner
decides it. A run that has to run starts on the first of the executors its demand names that has room for what it
uses (see `zest.exec.resources`), and waits when there is none. When the scheduler is interrupted or fails, it
cancels the runs that are executing. A run that fails marks everything that depends on it as not
run; without `keep_going` nothing new starts after a failure, and runs already started finish.

A run that is going to write something takes claims first, on the I/O thread pool (wiki Architecture §6, *Claims*).
When another invocation holds one, the run waits: it holds no executor room and shows the holder's log, and the
scheduler goes on with other runs. When the claim is released, the run is decided again.

The scheduler knows nothing of Zestfiles, the cache or the terminal. It is given three interfaces: `Planner`
(what to do with each run), `GraphGrowth` (fan-outs that expand while it runs) and `Events` (log records,
finished runs and failures).
"""

import heapq
import math
import random
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from enum import StrEnum
from typing import NamedTuple, Protocol

from zest.core.encoding import Encoded
from zest.core.errors import UsageError
from zest.core.expand import Expander
from zest.core.graph import Deferred, Graph
from zest.core.ir import Kind, RunId, TaskSpec
from zest.core.resources import LOCAL_EXECUTOR, Demand
from zest.exec import protocol
from zest.exec.executors.base import End, Executor, Handle, Process
from zest.exec.follow import Follower
from zest.exec.protocol import ErrorInfo, ResultEnvelope, WorkItem
from zest.exec.resources import Budget, Charge
from zest.state.claims import ClaimRef, Held, Holder, Previous, Taken
from zest.state.logs import LogRecord


class RunStatus(StrEnum):
    """Where a run stands in the schedule."""

    PENDING = "pending"  # not started
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    NOT_RUN = "not run"


class Summary(NamedTuple):
    """What happened to every run."""

    status: dict[RunId, RunStatus]
    results: dict[RunId, ResultEnvelope]
    """The envelope of each run that finished."""
    cause: dict[RunId, RunId]
    """For a NOT_RUN run, the run whose failure stopped it."""


IO_THREADS = 4
"""How many threads restore outputs and take and release claims. These wait on the filesystem, so they run on
threads of their own and need no run slot."""

CLAIM_RETRY_FIRST = 0.1
"""How long, in seconds, a run waits before it looks at a held claim again."""

CLAIM_RETRY_LAST = 2.0
"""The longest wait between two looks at a held claim. The wait grows by half each time, with some random spread, so
invocations that want the same claims don't try in step."""


class Start(NamedTuple):
    """The planner's answer for a run that has to run."""

    replaces_entry: bool = False
    """The run has a cache entry that can't be used, because the `local=` copies it needs are missing, so the
    run stores its entry over it."""
    claims: tuple[ClaimRef, ...] = ()
    """The claims the run holds, which its work item carries. The scheduler fills them in."""


class UpToDate(NamedTuple):
    """The planner's answer for a run whose outputs are in place."""

    envelope: ResultEnvelope
    """The run's result, from its cache entry."""


Restoration = Callable[[], ResultEnvelope | Start]
"""Work that puts a run's outputs in place and returns its envelope, or the `Start` that says the entry can't be
used after all (it was evicted, or its `local=` copies are missing) and the run has to run. It may raise
`UsageError` or `OSError`, which fail the run."""


class Restore(NamedTuple):
    """The planner's answer for a run whose cached outputs have to be put back."""

    job: Restoration
    """Puts the outputs in place. The scheduler calls it on a thread of its own."""


class Claim(NamedTuple):
    """What a run has to claim, and how to take it and give it back."""

    take: Callable[[Sequence[Previous]], Taken | Held]
    """Takes every claim of the run or none, on a thread of the I/O pool. It is given the dead holders that `Held`
    named in an earlier attempt, and may raise `OSError`."""
    release: Callable[[Sequence[ClaimRef]], None]
    """Gives claims back, on a thread of the I/O pool."""
    release_unstarted: Callable[[Sequence[ClaimRef]], None]
    """Gives back only the claims that no job has made its own, on a thread of the I/O pool."""


class Planner(Protocol):
    """Says what to do with each run: run it, find it up to date, or restore it."""

    def plan(
        self, run_id: RunId, results: Mapping[RunId, ResultEnvelope], holding: bool, /
    ) -> Start | UpToDate | Restore:
        """Decide a run whose dependencies have finished, on the scheduler's thread.

        Args:
            run_id: The run.
            results: The envelope of each finished run.
            holding: Whether the run holds the claims it needs, which a run that reads the state of the files it
                changes waits for.

        Returns:
            What to do with the run.

        Raises:
            UsageError: The run can't be decided or restored.
            OSError: The cache can't be read.
        """
        ...

    def claim(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope], /) -> Claim | None:
        """Find what a run that is about to start or be restored has to claim.

        Args:
            run_id: The run.
            results: The envelope of each finished run.

        Returns:
            The claims to take; None for a run that writes nothing and has no cache key to protect.

        Raises:
            UsageError: The places the run writes can't be worked out.
            OSError: The cache can't be read.
        """
        ...

    def demand(self, run_id: RunId, /) -> Demand:
        """Find what a run uses, which decides where and when it can start.

        Args:
            run_id: The run.

        Returns:
            The amount of each resource the run uses, and the limits of the pools it draws from.
        """
        ...

    def typical_duration(self, run_id: RunId, /) -> float:
        """Find how long a run of the same task usually takes, which orders the runs that are ready.

        Args:
            run_id: The run.

        Returns:
            The seconds; 0 when nothing is known about the task.
        """
        ...

    def item(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope], start: Start, /) -> WorkItem:
        """Build the work item for a run that has to run, when a slot is free for it.

        Args:
            run_id: The run.
            results: The envelope of each finished run.
            start: The answer that said the run has to run: from `plan`, or from the restoration that found
                nothing to restore.

        Returns:
            The work item to give the executor.
        """
        ...


class GraphGrowth(Protocol):
    """Expands fan-outs and checks the runs they add to the graph."""

    def fan_out(self, node: Deferred, results: Mapping[RunId, ResultEnvelope]) -> dict[str, list[Encoded]]:
        """Find the values of each awaited parameter of a deferred node, from its producers' results.

        Args:
            node: The deferred fan-out.
            results: The envelope of each finished run.

        Returns:
            The values to sweep, by parameter.

        Raises:
            UsageError: A result isn't a list of values.
        """
        ...

    def check_added(self, runs: Sequence[RunId]) -> str | None:
        """Check runs that a fan-out added against the whole graph.

        Args:
            runs: The ids of the added runs.

        Returns:
            The error to show; None when the runs are sound.
        """
        ...

    def check_source(self, run_id: RunId, envelope: ResultEnvelope) -> str | None:
        """Check a source that finished against every write in the graph.

        Args:
            run_id: The source's run.
            envelope: The source's result.

        Returns:
            The error to show; None when the source is sound.
        """
        ...


class Events(Protocol):
    """Where the scheduler reports what happens to runs."""

    def started(self, run_id: RunId, terminal: bool) -> None:
        """Take in a run that begins to execute on an executor.

        A run that is up to date or is restored doesn't begin to execute.

        Args:
            run_id: The run.
            terminal: Whether the run's process has the invoker's terminal.
        """
        ...

    def waiting(self, run_id: RunId, holder: Holder) -> None:
        """Take in a run that waits for another invocation, which holds a claim the run needs.

        The run's output is the holder's, which arrives through `record`.

        Args:
            run_id: The run.
            holder: The invocation, run and values that hold the claim.
        """
        ...

    def record(self, run_id: RunId, record: LogRecord) -> None:
        """Show a log record of a run.

        Args:
            run_id: The run that wrote the record.
            record: The record, which is shown as it arrives.
        """
        ...

    def finished(self, run_id: RunId, envelope: ResultEnvelope) -> None:
        """Take in a run that ended, by running or by being restored.

        Args:
            run_id: The run.
            envelope: What the run reported.

        Raises:
            UsageError: What the run ended with isn't what a fan-out was planned from.
            OSError: The file index can't take the run's records.
        """
        ...

    def failed(self, run_id: RunId, error: ErrorInfo) -> None:
        """Report a run that failed, or a fan-out that couldn't expand.

        Args:
            run_id: The run that failed, or the consumer of the fan-out.
            error: What went wrong.
        """
        ...


class _Started(NamedTuple):
    """A run that is executing."""

    run_id: RunId
    follower: Follower
    """Reads what the run writes to its log."""
    item: WorkItem
    charge: Charge
    """What the run takes of its executor and pools."""
    executor: Executor


class _Waiting(NamedTuple):
    """A run that waits for a claim another invocation holds."""

    log: str
    """The holder's live log."""
    follower: Follower
    """Reads what the holder writes to it."""
    delay: float
    """The wait before the last look at the claim, which the next is longer than."""
    due: float
    """When to look again, on the monotonic clock; infinity while the run is being decided."""


class Scheduler:
    """Runs a graph on executors, as many runs at once as their resources allow.

    `only` limits the scheduler to some runs of the graph, which must not wait for any other run or for a
    fan-out. `done` holds the envelopes of runs that already finished, such as sources evaluated before the
    fan-outs that depend on them were expanded; they aren't run again. A run in `done` whose envelope isn't
    OK counts as failed: what depends on it isn't run, and its failure isn't reported again.
    """

    def __init__(
        self,
        graph: Graph,
        specs: Mapping[str, TaskSpec],
        expander: Expander,
        executors: Sequence[Executor],
        planner: Planner,
        growth: GraphGrowth,
        events: Events,
        keep_going: bool = False,
        only: Collection[RunId] | None = None,
        done: Mapping[RunId, ResultEnvelope] | None = None,
    ) -> None:
        """Set up a scheduler for one graph.

        Args:
            graph: The graph of runs to execute. Fan-outs add runs to it.
            specs: The spec of each task, by task key.
            expander: Turns requests into runs and expands each run's parameters.
            executors: Run the work items. A run goes to the first executor that has room for it.
            planner: Decides each run.
            growth: Expands fan-outs and checks the runs they add.
            events: Receives what happens to runs.
            keep_going: Run what doesn't depend on a failed run, instead of stopping at the first failure.
            only: The runs to execute. All of them when None.
            done: The envelopes of runs that already finished.
        """
        self.graph = graph
        self.specs = specs
        self.expander = expander
        self.executors = executors
        self.planner = planner
        self.growth = growth
        self.events = events
        self.keep_going = keep_going
        self._only = only
        self._done = dict(done or {})
        self._budget = Budget([executor.capacity for executor in executors])
        self._index = {executor.name: i for i, executor in enumerate(executors)}
        self._status: dict[RunId, RunStatus] = {}
        self._results: dict[RunId, ResultEnvelope] = {}
        self._cause: dict[RunId, RunId] = {}
        self._needs: dict[str, set[str]] = {}  # run or node -> what it still waits for
        self._waiters: dict[str, list[str]] = {}  # run or node -> the runs and nodes waiting for it
        self._nodes: dict[str, Deferred] = {}
        self._rank: dict[RunId, int] = {}
        self._behind: dict[RunId, float] = {}  # run -> seconds of typical work from the run to the end of its chain
        self._ready: list[tuple[float, int, RunId]] = []  # (minus the work behind it, rank, run)
        self._queued: set[RunId] = set()
        self._held: list[tuple[float, int, RunId]] = []  # decided to run, and waiting for room
        self._large: dict[RunId, int] = {}  # held runs that use more CPUs than their executors have, and the executor
        # each waits to start on
        self._demands: dict[RunId, Demand] = {}  # what each held run uses
        self._rescan = False  # whether the held runs may fit now: a run ended, or a large run left the line
        self._running: dict[Handle, _Started] = {}
        self._restoring: dict[Future, RunId] = {}
        self._claiming: dict[Future, tuple[RunId, Claim]] = {}  # runs whose claims are being taken
        self._holding: dict[RunId, tuple[Claim, tuple[ClaimRef, ...]]] = {}  # runs that hold their claims
        self._waiting: dict[RunId, _Waiting] = {}  # runs that wait for a claim another invocation holds
        self._reserved: dict[RunId, tuple[int, Charge]] = {}  # room kept for runs while their claims are taken
        self._previous: dict[RunId, tuple[Previous, ...]] = {}  # dead holders a waiting run took claims over from
        self._missed: dict[RunId, Start] = {}  # runs whose restoration found nothing to restore, with its answer
        self._pool = ThreadPoolExecutor(IO_THREADS, thread_name_prefix="zest-io")  # starts threads on first use
        self._failed = False

    def run(self) -> Summary:
        """Run everything in the graph that can run.

        Returns:
            What happened to every run.
        """
        self._add([r for r in self.graph.order if self._only is None or r in self._only or r in self._done])
        try:
            while True:
                deciding = self._start_ready()
                if not self._running and not self._restoring and not self._claiming:
                    if deciding:
                        continue
                    if self._held and self._may_start():
                        if not self._rescan:  # a run placed since the last scan may have made room
                            self._fail_held()
                        continue
                    if not self._waiting or not self._may_start():
                        break
                pause = 0 if deciding else 0.05
                futures = [*self._restoring, *self._claiming]
                if self._running:
                    for end in self._poll(pause):
                        self._finish(end)
                elif futures:
                    wait(futures, timeout=pause, return_when=FIRST_COMPLETED)
                else:
                    time.sleep(pause)
                for future in [f for f in self._restoring if f.done()]:
                    self._restored(future, self._restoring.pop(future))
                for future in [f for f in self._claiming if f.done()]:
                    self._claimed(future, *self._claiming.pop(future))
                self._follow_waiting()
        finally:
            self._stop()
        return Summary(self._status, self._results, self._cause)

    def _stop(self) -> None:
        """Cancel what is running and give back the claims, after the work that was started on the I/O pool has ended.

        Restorations and claims that haven't started are cancelled. Those that have are waited for, because a
        restoration writes the places its claims protect, and claims that are taken meanwhile are given back
        afterwards. The claims of a running farm job stay: the job may still be writing, and they expire when its
        heartbeat stops (wiki Architecture §6, *Claims*).
        """
        farm: set[RunId] = set()
        for handle, started in self._running.items():
            self._status[started.run_id] = RunStatus.FAILED
            started.executor.cancel(handle)
            if started.executor.name != LOCAL_EXECUTOR:
                farm.add(started.run_id)
        for run_id in self._restoring.values():
            self._status[run_id] = RunStatus.FAILED
        for future in [*self._restoring, *self._claiming]:
            future.cancel()
        self._pool.shutdown(wait=True)
        taken = [
            (claim, future.result())
            for future, (_, claim) in self._claiming.items()
            if not future.cancelled() and future.exception() is None
        ]
        held = [(claim, refs) for run_id, (claim, refs) in self._holding.items() if run_id not in farm]
        for claim, outcome in taken:
            if isinstance(outcome, Taken):
                held.append((claim, outcome.refs))
        for claim, refs in held:
            try:
                claim.release(refs)
            except OSError:
                pass  # the claims expire when this process ends; the stop that is under way matters more
        self._holding.clear()

    def _poll(self, pause: float) -> list[End]:
        """Follow the logs of the running runs and find the ones that ended.

        Args:
            pause: The longest time to wait for an end, in seconds, shared between the executors that have runs.

        Returns:
            The ends, whose runs' last records haven't been shown yet.
        """
        busy = {id(started.executor): started.executor for started in self._running.values()}.values()
        ends: list[End] = []
        for executor in busy:
            ends.extend(executor.poll(pause / len(busy)))
        for started in list(self._running.values()):
            for record in started.follower.poll():
                self.events.record(started.run_id, record)
        return ends

    # graph -----------------------------------------------------------------------------------------------

    def _candidates(self, demand: Demand) -> list[int] | None:
        """Find the executors a run may go to.

        Args:
            demand: What the run uses, which names its executors.

        Returns:
            Their indexes in order of preference; None when the demand names none, which means every executor.
        """
        if not demand.executors:
            return None
        return [self._index[name] for name in demand.executors]

    def _blocked(self, candidates: list[int] | None) -> bool:
        """Say whether a large run is waiting to start on the first executor a run may go to.

        Args:
            candidates: The indexes of the executors the run may go to, from `_candidates`.

        Returns:
            True when the first of them takes no other run until a large run has started.
        """
        first = 0 if not candidates else candidates[0]
        return first in self._large.values()

    def _may_start(self) -> bool:
        """Say whether a new run may start.

        Returns:
            Always True with `keep_going`. Otherwise True until a run has failed.
        """
        return self.keep_going or not self._failed

    def _start_ready(self) -> bool:
        """Start the held runs that now have room, then decide ready runs and start the ones there is room for.

        A run that is up to date or is restored takes no room, so runs are decided while nothing more can start
        too: one per call, so that the running ones are still followed.

        Returns:
            True when more runs are waiting to be decided.
        """
        while self._may_start():
            self._start_held()
            if not self._ready:
                return False
            run_id = heapq.heappop(self._ready)[2]
            if self._status[run_id] == RunStatus.PENDING and not self._start(run_id):
                return bool(self._ready)
        return False

    def _start_held(self) -> None:
        """Start the held runs that have room now, the ones that are first in the order first.

        The held runs are looked at again only when a run has ended or a large run has stopped waiting, because
        nothing else gives them more room.
        """
        if not self._rescan:
            return
        self._rescan = False
        held, self._held = sorted(self._held), []
        for entry in held:
            run_id = entry[2]
            demand = self._demands[run_id]
            candidates = self._candidates(demand)
            if self._may_start() and self._budget.place(demand, self._blocked(candidates), candidates) is not None:
                if run_id in self._large:
                    del self._large[run_id]
                    self._rescan = True
                del self._demands[run_id]
                if self._status[run_id] == RunStatus.PENDING:
                    self._start(run_id)  # decided again, just before it starts
            else:
                self._held.append(entry)

    def _fail_held(self) -> None:
        """Fail the held runs, which nothing running can make room for.

        Called when nothing runs, so no executor will ever have more room than it has now.
        """
        held, self._held = sorted(self._held), []
        for _, _, run_id in held:
            demand = self._demands.pop(run_id)
            self._large.pop(run_id, None)
            if self._status[run_id] != RunStatus.PENDING:
                continue
            name = self.specs[self.graph.runs[run_id].task].name
            uses = ", ".join(f"{resource}={amount}" for resource, amount in demand.amounts.items())
            message = (
                f"`{name}` can't start: no executor has room for what it uses ({uses})\n"
                "use less in `@uses`, raise the limit of an executor (`local-resources` for this machine), or "
                "raise its pool in `pools(...)`"
            )
            self._complete(run_id, _failed_envelope(run_id, "NoRoom", UsageError(message)))

    def _priority(self, run_id: RunId) -> tuple[float, int, RunId]:
        """Order a run among the ones waiting: the most work behind it first, then the order of the graph.

        Args:
            run_id: The run.

        Returns:
            The entry for the run's heap.
        """
        return (-self._behind.get(run_id, 0.0), self._rank[run_id], run_id)

    def _measure_chains(self, added: Sequence[RunId]) -> None:
        """Work out how much typical work lies behind each added run and behind each run it depends on.

        The work behind a run is its own typical duration plus the most that any run consuming it has behind it.

        Args:
            added: The runs that were added to the scheduler.
        """
        consumers = self.graph.consumers()
        touched = set(added)
        todo = list(added)
        while todo:
            for edge in self.graph.edges.get(todo.pop(), ()):
                for producer in edge.producers:
                    if producer not in touched:
                        touched.add(producer)
                        todo.append(producer)
        waiting = {r: sum(1 for c in consumers.get(r, ()) if c in touched) for r in touched}
        todo = [r for r, count in waiting.items() if count == 0]
        while todo:  # consumers before the runs they consume
            run_id = todo.pop()
            after = max((self._behind.get(c, 0.0) for c in consumers.get(run_id, ())), default=0.0)
            self._behind[run_id] = self.planner.typical_duration(run_id) + after
            for edge in self.graph.edges.get(run_id, ()):
                for producer in edge.producers:
                    waiting[producer] -= 1
                    if waiting[producer] == 0:
                        todo.append(producer)

    def _add(self, runs: list[RunId]) -> None:
        """Take new runs into account: what each waits for, and which are ready.

        Every edge of every new run is registered before anything is settled, so a run can't become ready
        before it has found all it waits for.

        Args:
            runs: The ids of the new runs.

        Raises:
            ValueError: A run waits for a run the scheduler wasn't given, or, when it is limited to some runs, for a
                fan-out.
        """
        for run_id in runs:
            self._status[run_id] = RunStatus.PENDING
            self._rank[run_id] = len(self._rank)
            self._needs[run_id] = set()
            if run_id in self._done:
                self._results[run_id] = self._done[run_id]
                self._status[run_id] = (
                    RunStatus.DONE if self._done[run_id].status == protocol.Status.OK else RunStatus.FAILED
                )
                self._failed = self._failed or self._status[run_id] == RunStatus.FAILED
        runs = [r for r in runs if self._status[r] == RunStatus.PENDING]
        self._measure_chains(runs)
        doomed: list[tuple[RunId, RunId]] = []
        nodes: list[str] = []
        for run_id in runs:
            for edge in self.graph.edges.get(run_id, ()):
                if edge.node is not None:
                    node = self.graph.deferred[edge.node]
                    if self._only is not None:
                        raise ValueError(
                            f"run {run_id} waits for a fan-out, which a scheduler given only some runs can't expand"
                        )
                    failed = next(
                        (p for _, p in node.awaiting if self._status.get(p) in (RunStatus.FAILED, RunStatus.NOT_RUN)),
                        None,
                    )
                    if failed is not None:
                        doomed.append((run_id, failed))
                        continue
                    self._wait(run_id, edge.node)
                    nodes.append(edge.node)
                    self._register_node(node)
                for producer in edge.producers:
                    if producer not in self._status:
                        raise ValueError(f"run {run_id} waits for run {producer}, which this scheduler wasn't given")
                    if self._status[producer] in (RunStatus.FAILED, RunStatus.NOT_RUN):
                        doomed.append((run_id, producer))
                    else:
                        self._wait(run_id, producer)
        for run_id, producer in doomed:
            self._not_run(run_id, producer)
        for run_id in runs:
            self._settle(run_id)
        for node in nodes:
            self._settle(node)

    def _register_node(self, node: Deferred) -> None:
        """Record what a deferred fan-out waits for.

        Args:
            node: The fan-out. It waits for the runs whose results it sweeps.
        """
        self._nodes[node.id] = node
        self._needs[node.id] = set()
        for _, producer in node.awaiting:
            self._wait(node.id, producer)

    def _wait(self, who: str, prerequisite: str) -> None:
        """Record that a run or node waits for another, unless that one is done.

        Args:
            who: The run or node that waits.
            prerequisite: The run or node it waits for.
        """
        if self._status.get(prerequisite) == RunStatus.DONE:
            return
        self._needs[who].add(prerequisite)
        self._waiters.setdefault(prerequisite, []).append(who)

    def _settle(self, who: str) -> None:
        """Make a run ready, or expand a node, when everything it waits for is done.

        Args:
            who: The run or node.
        """
        if self._needs.get(who):
            return
        if who in self._nodes:
            self._expand(self._nodes.pop(who))
        elif self._status.get(who) == RunStatus.PENDING and who not in self._queued:
            self._queued.add(who)
            heapq.heappush(self._ready, self._priority(who))

    def _expand(self, node: Deferred) -> None:
        """Expand a deferred fan-out whose producers have finished.

        The runs it adds are scheduled. When the expansion fails, the consumer fails and what depends on it isn't run.

        Args:
            node: The fan-out.
        """
        consumer = node.consumer
        try:
            values = self.growth.fan_out(node, self._results)
            delta = self.expander.deferred(self.graph, node.id, values)
            problem = self.growth.check_added([r.id for r in delta.runs])
            if problem is not None:
                raise UsageError(problem)
        except UsageError as e:
            self._status[consumer] = RunStatus.FAILED
            self.events.failed(consumer, ErrorInfo("FanOutFailed", str(e), "", True))
            self._failed = True
            self._stop_dependants(consumer, consumer)
            return
        self._add([r.id for r in delta.runs])
        self._needs[consumer].discard(node.id)
        for producer in delta.edge.producers:
            if self._status[producer] in (RunStatus.FAILED, RunStatus.NOT_RUN):
                self._not_run(consumer, producer)
                return
            self._wait(consumer, producer)
        self._settle(consumer)

    def _stop_dependants(self, failed: RunId, cause: RunId) -> None:
        """Mark every run that waits, directly or not, for a failed run as not run.

        Args:
            failed: The run that failed or wasn't run.
            cause: The run to name as the reason for each run that is stopped.
        """
        todo = [failed]
        while todo:
            for waiter in self._waiters.pop(todo.pop(), ()):
                if waiter in self._nodes:
                    self._needs.pop(waiter, None)
                    waiter = self._nodes.pop(waiter).consumer
                if self._status.get(waiter) == RunStatus.PENDING:
                    self._status[waiter] = RunStatus.NOT_RUN
                    self._cause[waiter] = cause
                    todo.append(waiter)

    def _not_run(self, run_id: RunId, cause: RunId) -> None:
        """Mark a run as not run because a run it depends on failed, and stop what depends on it.

        Args:
            run_id: The run that can't run.
            cause: The failed run it depends on, or a run that stopped that one.
        """
        if self._status.get(run_id) != RunStatus.PENDING:
            return
        root = self._cause.get(cause, cause)
        self._status[run_id] = RunStatus.NOT_RUN
        self._cause[run_id] = root
        self._stop_dependants(run_id, root)

    # runs ------------------------------------------------------------------------------------------------

    def _start(self, run_id: RunId) -> bool:
        """Decide a run and start it, complete it or send it to be restored.

        The run is held for room when it has to run and no executor has room for it.

        Args:
            run_id: The ready run.

        Returns:
            False when the run was held; True otherwise.
        """
        action: Start | UpToDate | Restore
        if run_id in self._missed:
            action = self._missed[run_id]
        else:
            try:
                action = self.planner.plan(run_id, self._results, run_id in self._holding)
            except (UsageError, OSError) as e:
                self._complete(run_id, _failed_envelope(run_id, "CacheFailed", e))
                return True
        if isinstance(action, UpToDate):
            self._complete(run_id, action.envelope)
            return True
        if not isinstance(action, Start):
            self._unreserve(run_id)
        if isinstance(action, Restore):
            if self._claim(run_id, None):
                return True
            self._status[run_id] = RunStatus.RUNNING
            self._restoring[self._pool.submit(action.job)] = run_id
            return True
        try:
            demand = self.planner.demand(run_id)
        except UsageError as e:
            self._complete(run_id, _failed_envelope(run_id, "DemandFailed", e))
            return True
        if run_id in self._reserved:
            index, charge = self._reserved.pop(run_id)
        else:
            candidates = self._candidates(demand)
            placed = self._budget.place(demand, self._blocked(candidates), candidates)
            if placed is None:
                if self._budget.too_large(demand, candidates):
                    self._large[run_id] = 0 if not candidates else candidates[0]
                self._demands[run_id] = demand
                self._held.append(self._priority(run_id))
                return False
            index, charge = placed, self._budget.take(placed, demand)
            if self._claim(run_id, (index, charge)):
                return True
        if run_id in self._holding:
            action = action._replace(claims=self._holding[run_id][1])
        item = self.planner.item(run_id, self._results, action)
        executor = self.executors[index]
        handle = executor.start(item, demand.amounts)
        self._status[run_id] = RunStatus.RUNNING
        self._running[handle] = _Started(run_id, Follower(item.log), item, charge, executor)
        self.events.started(run_id, handle.terminal)
        return True

    def _claim(self, run_id: RunId, room: tuple[int, Charge] | None) -> bool:
        """Ask for the claims of a run that is about to start or be restored, unless it holds them already.

        The claims are taken on the I/O pool. The run is decided and started again once it holds them. A run that
        is going to start keeps the room it was given meanwhile, so that runs whose claims are taken at the same
        time don't claim more than the executors can run.

        Args:
            run_id: The run.
            room: The executor's index and what the run takes of it; None for a restoration, which takes no room.

        Returns:
            True when the run has to wait for its claims, or failed because they can't be worked out; False when
            it holds its claims or has none to take.
        """
        if run_id in self._holding:
            return False
        try:
            claim = self.planner.claim(run_id, self._results)
        except (UsageError, OSError) as e:
            if room is not None:
                self._budget.give_back(room[1])
                self._rescan = True
            self._complete(run_id, _failed_envelope(run_id, "ClaimFailed", e))
            return True
        if claim is None:
            return False
        if room is not None:
            self._reserved[run_id] = room
        self._claiming[self._pool.submit(claim.take, self._previous.get(run_id, ()))] = (run_id, claim)
        return True

    def _unreserve(self, run_id: RunId) -> None:
        """Give back the room a run kept while its claims were taken.

        Args:
            run_id: The run.
        """
        room = self._reserved.pop(run_id, None)
        if room is not None:
            self._budget.give_back(room[1])
            self._rescan = True

    def _claimed(self, future: Future, run_id: RunId, claim: Claim) -> None:
        """Take in the outcome of taking a run's claims.

        A run that holds its claims is decided again, in case another invocation stored its result meanwhile. A run
        whose claim is held waits.

        Args:
            future: The attempt, which has finished.
            run_id: The run.
            claim: The claims it was for.
        """
        try:
            outcome = future.result()
        except OSError as e:
            self._complete(run_id, _failed_envelope(run_id, "ClaimFailed", e))
            return
        if isinstance(outcome, Held):
            self._unreserve(run_id)
            self._missed.pop(run_id, None)  # what the run finds when it is decided after the wait may differ
            if outcome.previous:
                self._previous[run_id] = outcome.previous
            self._wait_for(run_id, outcome.holder)
            return
        self._stop_waiting(run_id)
        self._previous.pop(run_id, None)
        self._holding[run_id] = (claim, outcome.refs)
        heapq.heappush(self._ready, self._priority(run_id))

    def _wait_for(self, run_id: RunId, holder: Holder) -> None:
        """Put a run to wait for a holder, and look at its claim again later.

        Args:
            run_id: The run.
            holder: Who holds the claim the run needs.
        """
        before = self._waiting.get(run_id)
        if before is None:
            self.events.waiting(run_id, holder)
            delay = CLAIM_RETRY_FIRST
            follower = Follower(holder.log)
        else:
            delay = min(before.delay * 1.5, CLAIM_RETRY_LAST)
            follower = before.follower if before.log == holder.log else Follower(holder.log)
        due = time.monotonic() + delay * random.uniform(0.5, 1.0)
        self._waiting[run_id] = _Waiting(holder.log, follower, delay, due)

    def _stop_waiting(self, run_id: RunId) -> None:
        """Show what the holder wrote since the last look, and stop following it.

        Args:
            run_id: The run, which no longer waits.
        """
        waiting = self._waiting.pop(run_id, None)
        if waiting is not None:
            for record in waiting.follower.poll():
                self.events.record(run_id, record)

    def _follow_waiting(self) -> None:
        """Show what the holders of the claims the waiting runs need write, and decide the runs whose time has come."""
        now = time.monotonic()
        for run_id, waiting in list(self._waiting.items()):
            for record in waiting.follower.poll():
                self.events.record(run_id, record)
            if waiting.due <= now:
                self._waiting[run_id] = waiting._replace(due=math.inf)
                heapq.heappush(self._ready, self._priority(run_id))

    def _give_back(self, run_id: RunId) -> None:
        """Give back the claims a run holds, on the I/O pool, and forget them.

        Args:
            run_id: The run.
        """
        held = self._holding.pop(run_id, None)
        if held is not None:
            self._pool.submit(held[0].release, held[1])

    def _restored(self, future: Future, run_id: RunId) -> None:
        """Take in a restoration that ended.

        The run is complete, fails, or, when there was nothing to restore, runs.

        Args:
            future: The restoration.
            run_id: The run it belongs to.
        """
        try:
            envelope = future.result()
        except (UsageError, OSError) as e:
            self._complete(run_id, _failed_envelope(run_id, "CacheFailed", e))
            return
        if isinstance(envelope, ResultEnvelope):
            self._complete(run_id, envelope)
            return
        self._missed[run_id] = envelope
        self._status[run_id] = RunStatus.PENDING
        heapq.heappush(self._ready, self._priority(run_id))

    def _finish(self, end: End) -> None:
        """Take in a run that a worker ended.

        The run's last log records are shown, and a source's result is checked against the graph.

        Args:
            end: How the run ended.
        """
        run_id, follower, item, charge, executor = self._running.pop(end.handle)
        self._budget.give_back(charge)
        self._rescan = True
        for record in follower.poll():
            self.events.record(run_id, record)
        envelope = end.envelope
        if envelope is not None and envelope.status == protocol.Status.CANCELLED:
            # The run's claims were taken over, so another invocation holds them now: decide the run again.
            self._give_back(run_id)
            self._missed.pop(run_id, None)
            self._status[run_id] = RunStatus.PENDING
            heapq.heappush(self._ready, self._priority(run_id))
            return
        if envelope is None:
            if executor.name == LOCAL_EXECUTOR:
                self._give_back(run_id)  # the worker has ended, and its processes with it
            else:
                # A farm job that may still run keeps the claims it made its own until they expire. The claims
                # no job started on still name this invocation, which stays alive, so they are given back.
                held = self._holding.pop(run_id, None)
                if held is not None:
                    self._pool.submit(held[0].release_unstarted, held[1])
            envelope = ResultEnvelope(
                run=item.run,
                status=protocol.Status.FAILED,
                error=ErrorInfo("WorkerDied", died_message(end.status, end.detail, end.what), "", True),
            )
        self._holding.pop(run_id, None)  # the job gave its claims back
        if envelope.status == protocol.Status.OK and self.specs[self.graph.runs[run_id].task].kind == Kind.SOURCE:
            problem = self.growth.check_source(run_id, envelope)
            if problem is not None:
                error = ErrorInfo("CheckFailed", problem, "", True)
                envelope = envelope._replace(status=protocol.Status.FAILED, error=error)
        self._complete(run_id, envelope)

    def _complete(self, run_id: RunId, envelope: ResultEnvelope) -> None:
        """Record the result of a run, from a worker or from the cache, and move what waits for it.

        Args:
            run_id: The run.
            envelope: Its result.
        """
        self._stop_waiting(run_id)
        self._previous.pop(run_id, None)
        self._unreserve(run_id)
        self._give_back(run_id)
        try:
            self.events.finished(run_id, envelope)
        except (UsageError, OSError) as e:
            if envelope.status == protocol.Status.OK:
                envelope = _failed_envelope(run_id, "FinishFailed", e)
        self._results[run_id] = envelope
        if envelope.status == protocol.Status.OK:
            self._status[run_id] = RunStatus.DONE
            for waiter in self._waiters.pop(run_id, ()):
                if waiter not in self._needs:
                    continue  # a node that was dropped when another producer failed
                self._needs[waiter].discard(run_id)
                self._settle(waiter)
        else:
            self._status[run_id] = RunStatus.FAILED
            self._failed = True
            self.events.failed(run_id, envelope.error or ErrorInfo("Failed", "the task failed", "", True))
            self._stop_dependants(run_id, run_id)


def _failed_envelope(run_id: RunId, kind: str, error: Exception) -> ResultEnvelope:
    """Build the result of a run that couldn't be decided, restored or finished because of an error.

    Args:
        run_id: The run.
        kind: The failure's kind, which the report names.
        error: The error that stopped the run.

    Returns:
        A failed envelope whose error shows the message of `error`.
    """
    return ResultEnvelope(run=run_id, status=protocol.Status.FAILED, error=ErrorInfo(kind, str(error), "", True))


def died_message(status: int | None, detail: str = "", what: Process = Process.WORKER) -> str:
    """Word what to tell the user when a worker or job ended without reporting a result.

    Args:
        status: The exit status of the process that ran it, negative for a signal; None when it isn't known.
        detail: The end of that process's error output, shown when there is any.
        what: What ran the item.

    Returns:
        The message.
    """
    if status is not None and status < 0:
        text = f"the {what} was killed by signal {-status}"
    elif status is None:
        text = f"the {what} didn't start or ended before it reported a result"
    else:
        text = f"the {what} exited with status {status} before it reported a result"
    if detail:
        text += f"\nthe {what}'s error output ended with:\n{detail}"
    return text
