"""The scheduler: an event loop on the invoker's main thread (wiki Architecture §7).

Its events are a run becoming ready, a run finishing, and a deferred fan-out expanding. A run is ready when
the runs it depends on have finished. Just before a run starts, the decision function is called. A run
that fails marks everything that depends on it as not run; without `keep_going` nothing new starts after a
failure, and runs already started finish.
"""

import heapq
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from enum import StrEnum
from typing import NamedTuple, Protocol

from zest.core.encoding import Encoded
from zest.core.errors import UsageError
from zest.core.expand import Deferred, Expander, Graph
from zest.core.ir import Kind, RunId, TaskSpec
from zest.exec import protocol
from zest.exec.executors.base import Executor
from zest.exec.follow import Follower
from zest.exec.protocol import ErrorInfo, ResultEnvelope, WorkItem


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

# Work that puts a run's outputs in place and returns its envelope, or None when the entry can't be used after
# all and the run has to run. It may raise `UsageError` or `OSError`, which fail the run.
Restoration = Callable[[], ResultEnvelope | None]


class Hooks(Protocol):
    """What the scheduler needs from the invocation: work items, fan-out values and reporting."""

    def item(self, run: RunId, results: Mapping[RunId, ResultEnvelope]) -> WorkItem:
        """The work item for a run whose dependencies have finished."""
        ...

    def fan_out(self, node: Deferred, results: Mapping[RunId, ResultEnvelope]) -> dict[str, list[Encoded]]:
        """The values of each awaited parameter of a deferred node, from its producers' results.

        Raises:
            UsageError: a result isn't a list of values.
        """
        ...

    def check_added(self, runs: Sequence[RunId]) -> str | None:
        """The error for runs a fan-out added, checked against the whole graph, or None."""
        ...

    def check_source(self, run: RunId, envelope: ResultEnvelope) -> str | None:
        """The error for a source that finished, checked against every write in the graph, or None."""
        ...

    def cached(self, run: RunId, results: Mapping[RunId, ResultEnvelope]) -> ResultEnvelope | Restoration | None:
        """Decide a run whose dependencies have finished, on the scheduler's thread. Returns the result of a run
        that was found up to date, a `Restoration` for a run whose outputs have to be put back (the scheduler
        calls it on a thread of its own), and None when it has to run."""
        ...

    def finished(self, run: RunId, envelope: ResultEnvelope) -> None:
        """A run ended, by running or by being restored."""
        ...

    def record(self, record) -> None:
        """Show a log record of a run."""
        ...

    def failed(self, run: RunId, error: ErrorInfo) -> None:
        """A run failed, or couldn't fan out."""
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
        hooks: Hooks,
        keep_going: bool = False,
        max_running: int = 1,
        only: Collection[RunId] | None = None,
        done: Mapping[RunId, ResultEnvelope] | None = None,
    ):
        self.graph = graph
        self.specs = specs
        self.expander = expander
        self.executor = executor
        self.hooks = hooks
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
        self._missed: set[RunId] = set()  # runs whose restoration found nothing to restore
        self._pool: ThreadPoolExecutor | None = None
        self._failed = False

    def run(self) -> Summary:
        """Run everything in the graph that can run, and return what happened."""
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
                            self.hooks.record(record)
                    for end in ends:
                        self._finish(end)
                else:
                    wait(self._restoring, timeout=pause, return_when=FIRST_COMPLETED)
                for future in [f for f in self._restoring if f.done()]:
                    self._restored(future, self._restoring.pop(future))
        finally:
            for run, _, _ in self._running.values():
                self._status[run] = RunStatus.FAILED
            for run in self._restoring.values():
                self._status[run] = RunStatus.FAILED
            if self._pool is not None:
                self._pool.shutdown(wait=True, cancel_futures=True)
        return Summary(self._status, self._results, self._cause)

    # graph -----------------------------------------------------------------------------------------------

    def _may_start(self) -> bool:
        return self.keep_going or not self._failed

    def _start_ready(self) -> bool:
        """Decide ready runs, and start the ones there is room for. A run that is up to date or is restored takes
        no slot, so runs are decided while the slots are full too: one per call, so that the running ones are still
        followed. Returns whether more are waiting to be decided."""
        while self._may_start():
            full = len(self._running) >= self.max_running
            if self._held and not full and (not self._ready or self._held[0] < self._ready[0]):
                rid = heapq.heappop(self._held)[1]  # decided again, just before it starts
            elif self._ready:
                rid = heapq.heappop(self._ready)[1]
            else:
                break
            if self._status[rid] == RunStatus.PENDING:
                self._start(rid)
            if full:
                return bool(self._ready)
        return False

    def _add(self, runs: list[RunId]) -> None:
        """Take new runs into account: what each waits for, and which are ready.

        Every edge of every new run is registered before anything is settled, so a run can't become ready
        before it has found all it waits for.
        """
        for rid in runs:
            self._status[rid] = RunStatus.PENDING
            self._rank[rid] = len(self._rank)
            self._needs[rid] = set()
            if rid in self._done:
                self._results[rid] = self._done[rid]
                self._status[rid] = RunStatus.DONE if self._done[rid].status == protocol.Status.OK else RunStatus.FAILED
                self._failed = self._failed or self._status[rid] == RunStatus.FAILED
        runs = [r for r in runs if self._status[r] == RunStatus.PENDING]
        doomed: list[tuple[RunId, RunId]] = []
        nodes: list[str] = []
        for rid in runs:
            for edge in self.graph.edges.get(rid, ()):
                if edge.node is not None:
                    node = self.graph.deferred[edge.node]
                    if self._only is not None:
                        raise ValueError(
                            f"run {rid} waits for a fan-out, which a scheduler given only some runs can't expand"
                        )
                    failed = next(
                        (p for _, p in node.awaiting if self._status.get(p) in (RunStatus.FAILED, RunStatus.NOT_RUN)),
                        None,
                    )
                    if failed is not None:
                        doomed.append((rid, failed))
                        continue
                    self._wait(rid, edge.node)
                    nodes.append(edge.node)
                    self._register_node(node)
                for producer in edge.producers:
                    if producer not in self._status:
                        raise ValueError(f"run {rid} waits for run {producer}, which this scheduler wasn't given")
                    if self._status[producer] in (RunStatus.FAILED, RunStatus.NOT_RUN):
                        doomed.append((rid, producer))
                    else:
                        self._wait(rid, producer)
        for rid, producer in doomed:
            self._not_run(rid, producer)
        for rid in runs:
            self._settle(rid)
        for node in nodes:
            self._settle(node)

    def _register_node(self, node: Deferred) -> None:
        self._nodes[node.id] = node
        self._needs[node.id] = set()
        for _, producer in node.awaiting:
            self._wait(node.id, producer)

    def _wait(self, who: str, prerequisite: str) -> None:
        if self._status.get(prerequisite) == RunStatus.DONE:
            return
        self._needs[who].add(prerequisite)
        self._waiters.setdefault(prerequisite, []).append(who)

    def _settle(self, who: str) -> None:
        """A run or node whose prerequisites are all done becomes ready, or expands."""
        if self._needs.get(who):
            return
        if who in self._nodes:
            self._expand(self._nodes.pop(who))
        elif self._status.get(who) == RunStatus.PENDING and who not in self._queued:
            self._queued.add(who)
            heapq.heappush(self._ready, (self._rank[who], who))

    def _expand(self, node: Deferred) -> None:
        consumer = node.consumer
        try:
            values = self.hooks.fan_out(node, self._results)
            delta = self.expander.deferred(self.graph, node.id, values)
            problem = self.hooks.check_added([r.id for r in delta.runs])
            if problem is not None:
                raise UsageError(problem)
        except UsageError as e:
            self._status[consumer] = RunStatus.FAILED
            self.hooks.failed(consumer, ErrorInfo("FanOutFailed", str(e), "", True))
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
        """Mark every run that waits, directly or not, for `failed` as not run because of `cause`."""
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

    def _not_run(self, run: RunId, cause: RunId) -> None:
        """`run` can't run because `cause` (or what stopped `cause`) failed."""
        if self._status.get(run) != RunStatus.PENDING:
            return
        root = self._cause.get(cause, cause)
        self._status[run] = RunStatus.NOT_RUN
        self._cause[run] = root
        self._stop_dependants(run, root)

    # runs ------------------------------------------------------------------------------------------------

    def _start(self, rid: RunId) -> None:
        hit = None
        if rid not in self._missed:
            try:
                hit = self.hooks.cached(rid, self._results)
            except (UsageError, OSError) as e:
                self._complete(rid, _failed_envelope(rid, "CacheFailed", e))
                return
        if isinstance(hit, ResultEnvelope):
            self._complete(rid, hit)
            return
        if hit is not None:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(RESTORE_THREADS, thread_name_prefix="zest-restore")
            self._status[rid] = RunStatus.RUNNING
            self._restoring[self._pool.submit(hit)] = rid
            return
        if len(self._running) >= self.max_running:
            heapq.heappush(self._held, (self._rank[rid], rid))
            return
        item = self.hooks.item(rid, self._results)
        handle = self.executor.start(item, {})
        self._status[rid] = RunStatus.RUNNING
        self._running[handle] = (rid, Follower(item.log), item)

    def _restored(self, future: Future, rid: RunId) -> None:
        """A restoration ended: the run is complete, fails, or, when there was nothing to restore, runs."""
        try:
            envelope = future.result()
        except (UsageError, OSError) as e:
            self._complete(rid, _failed_envelope(rid, "CacheFailed", e))
            return
        if envelope is not None:
            self._complete(rid, envelope)
            return
        self._missed.add(rid)
        self._status[rid] = RunStatus.PENDING
        heapq.heappush(self._ready, (self._rank[rid], rid))

    def _finish(self, end) -> None:
        rid, follower, item = self._running.pop(end.handle)
        for record in follower.poll():
            self.hooks.record(record)
        envelope = end.envelope
        if envelope is None:
            envelope = ResultEnvelope(
                run=item.run,
                status=protocol.Status.FAILED,
                error=ErrorInfo("WorkerDied", died_message(end.status, end.detail), "", True),
            )
        if envelope.status == protocol.Status.OK and self.specs[self.graph.runs[rid].task].kind == Kind.SOURCE:
            problem = self.hooks.check_source(rid, envelope)
            if problem is not None:
                error = ErrorInfo("CheckFailed", problem, "", True)
                envelope = envelope._replace(status=protocol.Status.FAILED, error=error)
        self._complete(rid, envelope)

    def _complete(self, rid: RunId, envelope: ResultEnvelope) -> None:
        """A run has its result, from a worker or from the cache."""
        try:
            self.hooks.finished(rid, envelope)
        except (UsageError, OSError) as e:
            if envelope.status == protocol.Status.OK:
                envelope = _failed_envelope(rid, "FinishFailed", e)
        self._results[rid] = envelope
        if envelope.status == protocol.Status.OK:
            self._status[rid] = RunStatus.DONE
            for waiter in self._waiters.pop(rid, ()):
                if waiter not in self._needs:
                    continue  # a node that was dropped when another producer failed
                self._needs[waiter].discard(rid)
                self._settle(waiter)
        else:
            self._status[rid] = RunStatus.FAILED
            self._failed = True
            self.hooks.failed(rid, envelope.error or ErrorInfo("Failed", "the task failed", "", True))
            self._stop_dependants(rid, rid)


def _failed_envelope(rid: RunId, kind: str, error: Exception) -> ResultEnvelope:
    """The result of a run that couldn't be decided, restored or finished because of `error`."""
    return ResultEnvelope(run=rid, status=protocol.Status.FAILED, error=ErrorInfo(kind, str(error), "", True))


def died_message(status: int | None, detail: str = "") -> str:
    """What to tell the user when a worker ended without reporting a result."""
    if status is not None and status < 0:
        text = f"the worker was killed by signal {-status}"
    else:
        text = f"the worker exited with status {status} before it reported a result"
    if detail:
        text += f"\nthe worker's error output ended with:\n{detail}"
    return text
