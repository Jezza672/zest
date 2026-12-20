"""The scheduler: an event loop on the invoker's main thread (wiki Architecture §7).

Its events are a run becoming ready, a run finishing, and a deferred fan-out expanding. A run is ready when
the runs it depends on have finished. Just before a run starts, the planner decides it. A run that fails
marks everything that depends on it as not run; without `keep_going` nothing new starts after a failure, and
runs already started finish.

The scheduler knows nothing of Zestfiles, the cache or the terminal. It is given three interfaces: `Planner`
(what to do with each run), `GraphGrowth` (fan-outs that expand while it runs) and `Events` (log records,
finished runs and failures).
"""

import heapq
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from enum import StrEnum
from typing import NamedTuple, Protocol

from zest.core.encoding import Encoded
from zest.core.errors import UsageError
from zest.core.expand import Expander
from zest.core.graph import Deferred, Graph
from zest.core.ir import Kind, RunId, TaskSpec
from zest.exec import protocol
from zest.exec.executors.base import End, Executor
from zest.exec.follow import Follower
from zest.exec.protocol import ErrorInfo, ResultEnvelope, WorkItem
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


RESTORE_THREADS = 4  # restores wait on the filesystem, so they run on threads of their own and need no run slot


class Start(NamedTuple):
    """The planner's answer for a run that has to run."""

    replaces_entry: bool = False
    """The run has a cache entry that can't be used, because the `local=` copies it needs are missing, so the
    run stores its entry over it."""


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


class Planner(Protocol):
    """Says what to do with each run: run it, find it up to date, or restore it."""

    def plan(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope], /) -> Start | UpToDate | Restore:
        """Decide a run whose dependencies have finished, on the scheduler's thread.

        Args:
            run_id: The run.
            results: The envelope of each finished run.

        Returns:
            What to do with the run.

        Raises:
            UsageError: The run can't be decided or restored.
            OSError: The cache can't be read.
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

    def record(self, record: LogRecord) -> None:
        """Show a log record of a run.

        Args:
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


class Scheduler:
    """Runs a graph on an executor, one run at a time unless `max_running` says more.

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
        executor: Executor,
        planner: Planner,
        growth: GraphGrowth,
        events: Events,
        keep_going: bool = False,
        max_running: int = 1,
        only: Collection[RunId] | None = None,
        done: Mapping[RunId, ResultEnvelope] | None = None,
    ) -> None:
        """Set up a scheduler for one graph.

        Args:
            graph: The graph of runs to execute. Fan-outs add runs to it.
            specs: The spec of each task, by task key.
            expander: Turns requests into runs and expands each run's parameters.
            executor: Runs the work items.
            planner: Decides each run.
            growth: Expands fan-outs and checks the runs they add.
            events: Receives what happens to runs.
            keep_going: Run what doesn't depend on a failed run, instead of stopping at the first failure.
            max_running: The most runs executing at once.
            only: The runs to execute. All of them when None.
            done: The envelopes of runs that already finished.
        """
        self.graph = graph
        self.specs = specs
        self.expander = expander
        self.executor = executor
        self.planner = planner
        self.growth = growth
        self.events = events
        self.keep_going = keep_going
        self.max_running = max_running
        self._only = only
        self._done = dict(done or {})
        self._status: dict[RunId, RunStatus] = {}
        self._results: dict[RunId, ResultEnvelope] = {}
        self._cause: dict[RunId, RunId] = {}
        self._needs: dict[str, set[str]] = {}  # run or node -> what it still waits for
        self._waiters: dict[str, list[str]] = {}  # run or node -> the runs and nodes waiting for it
        self._nodes: dict[str, Deferred] = {}
        self._rank: dict[RunId, int] = {}
        self._ready: list[tuple[int, RunId]] = []
        self._queued: set[RunId] = set()
        self._held: list[tuple[int, RunId]] = []  # decided to run, and waiting for a slot
        self._running: dict[object, tuple[RunId, Follower, WorkItem]] = {}
        self._restoring: dict[Future, RunId] = {}
        self._missed: dict[RunId, Start] = {}  # runs whose restoration found nothing to restore, with its answer
        self._pool = ThreadPoolExecutor(
            RESTORE_THREADS, thread_name_prefix="zest-restore"
        )  # starts threads on first use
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
                if not self._running and not self._restoring:
                    if deciding:
                        continue
                    break
                pause = 0 if deciding else 0.05
                if self._running:
                    ends = self.executor.poll(pause)
                    for _, follower, _ in list(self._running.values()):
                        for record in follower.poll():
                            self.events.record(record)
                    for end in ends:
                        self._finish(end)
                else:
                    wait(self._restoring, timeout=pause, return_when=FIRST_COMPLETED)
                for future in [f for f in self._restoring if f.done()]:
                    self._restored(future, self._restoring.pop(future))
        finally:
            for run_id, _, _ in self._running.values():
                self._status[run_id] = RunStatus.FAILED
            for run_id in self._restoring.values():
                self._status[run_id] = RunStatus.FAILED
            self._pool.shutdown(wait=True, cancel_futures=True)
        return Summary(self._status, self._results, self._cause)

    # graph -----------------------------------------------------------------------------------------------

    def _may_start(self) -> bool:
        """Say whether a new run may start.

        Returns:
            Always True with `keep_going`. Otherwise True until a run has failed.
        """
        return self.keep_going or not self._failed

    def _start_ready(self) -> bool:
        """Decide ready runs, and start the ones there is room for.

        A run that is up to date or is restored takes no slot, so runs are decided while the slots are full
        too: one per call, so that the running ones are still followed.

        Returns:
            True when more runs are waiting to be decided.
        """
        while self._may_start():
            full = len(self._running) >= self.max_running
            if self._held and not full and (not self._ready or self._held[0] < self._ready[0]):
                run_id = heapq.heappop(self._held)[1]  # decided again, just before it starts
            elif self._ready:
                run_id = heapq.heappop(self._ready)[1]
            else:
                break
            if self._status[run_id] == RunStatus.PENDING:
                self._start(run_id)
            if full:
                return bool(self._ready)
        return False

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
            heapq.heappush(self._ready, (self._rank[who], who))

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

    def _start(self, run_id: RunId) -> None:
        """Decide a run and start it, complete it or send it to be restored.

        The run is held for a free slot when it has to run and none is free.

        Args:
            run_id: The ready run.
        """
        action: Start | UpToDate | Restore
        if run_id in self._missed:
            action = self._missed[run_id]
        else:
            try:
                action = self.planner.plan(run_id, self._results)
            except (UsageError, OSError) as e:
                self._complete(run_id, _failed_envelope(run_id, "CacheFailed", e))
                return
        if isinstance(action, UpToDate):
            self._complete(run_id, action.envelope)
            return
        if isinstance(action, Restore):
            self._status[run_id] = RunStatus.RUNNING
            self._restoring[self._pool.submit(action.job)] = run_id
            return
        if len(self._running) >= self.max_running:
            heapq.heappush(self._held, (self._rank[run_id], run_id))
            return
        item = self.planner.item(run_id, self._results, action)
        handle = self.executor.start(item, {})
        self._status[run_id] = RunStatus.RUNNING
        self._running[handle] = (run_id, Follower(item.log), item)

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
        heapq.heappush(self._ready, (self._rank[run_id], run_id))

    def _finish(self, end: End) -> None:
        """Take in a run that a worker ended.

        The run's last log records are shown, and a source's result is checked against the graph.

        Args:
            end: How the run ended.
        """
        run_id, follower, item = self._running.pop(end.handle)
        for record in follower.poll():
            self.events.record(record)
        envelope = end.envelope
        if envelope is None:
            envelope = ResultEnvelope(
                run=item.run,
                status=protocol.Status.FAILED,
                error=ErrorInfo("WorkerDied", died_message(end.status, end.detail), "", True),
            )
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


def died_message(status: int | None, detail: str = "") -> str:
    """Word what to tell the user when a worker ended without reporting a result.

    Args:
        status: The worker's exit status, negative for a signal; None when it isn't known.
        detail: The end of the worker's error output, shown when there is any.

    Returns:
        The message.
    """
    if status is not None and status < 0:
        text = f"the worker was killed by signal {-status}"
    else:
        text = f"the worker exited with status {status} before it reported a result"
    if detail:
        text += f"\nthe worker's error output ended with:\n{detail}"
    return text
