"""A session driven by the pytest plugin: selected tests become requested runs, with one session for each project root.

pytest collects tests before it runs any, so the session works in two steps. `PytestSession.collect` loads one
Zestfile and lists its `@test` tasks as `Point`s, one for each run of a task, evaluating the sources that a test
sweeps one of its own parameters over (wiki Architecture §8, *pytest plugin*). `PytestSession.run` takes the points
pytest selected and runs them as the requested runs of one Zest invocation. It calls `report` with an `ItemResult`
for each point as soon as the point's outcome is known, in the order the runs finish.

The session describes outcomes as facts (`ItemResult`). The plugin words them with `surfaces/reports` and calls
pytest's reporting hooks. Nothing here imports pytest.
"""

import contextlib
import functools
import os
import sys
import types
import warnings
from collections import Counter
from collections.abc import Callable, Generator, Mapping, Sequence
from enum import StrEnum
from typing import NamedTuple

from zest.core import ir
from zest.core.encoding import Encoded
from zest.core.errors import UsageError, ZestError
from zest.core.expand import Awaiting, Expander
from zest.core.graph import Graph, Run
from zest.core.ir import RunId, TaskSpec
from zest.exec import protocol
from zest.exec.protocol import ResultEnvelope
from zest.frontend import importhook, locate
from zest.frontend.declarations import Mark, TaskDecl
from zest.session import graphing, loading
from zest.session.demands import Demands
from zest.session.events import RunEvents
from zest.session.graphing import Built, Evaluate, Evaluation, Growth, Outcome
from zest.session.invocation import Invocation
from zest.session.loading import Project, Zestfiles
from zest.session.placement import local_capacity
from zest.session.planning import Planner
from zest.session.ports import CommandLine, FailedRun, Terminal
from zest.session.running import Runner
from zest.session.workspace import Workspace
from zest.state.errors import StateError
from zest.state.logs import LogKind, LogRecord

LOG_TAIL_BYTES = 16384
"""How much of the end of a run's log is kept for the report of its failure."""


class Verdict(StrEnum):
    """How a test ended."""

    PASSED = "passed"
    FAILED = "failed"
    """The test's own run failed."""
    ERROR = "error"
    """The test didn't run because a run it needs failed, or because the invocation couldn't run it."""
    SKIPPED = "skipped"
    """The test was left out before the invocation, because a skip mark applies; `message` says why."""


class Point(NamedTuple):
    """One test that pytest can select: a run of a `@test` task, or the one item of a task whose runs can't be listed."""

    root: str
    """The project root of the task's Zestfile."""
    zestfile: str
    """The absolute path of the Zestfile that defines the task."""
    task: str
    """The task's name."""
    label: str
    """The values of the parameters that the task sweeps over for this run, as `name=value` pairs joined by commas.
    Empty for a task with a single run. Runs whose values read the same get a numeric suffix that tells them
    apart."""
    marks: tuple[Mark, ...]
    """The marks of the task: those `zest.mark` recorded, then those `@pytest.mark` stored on it."""

    @property
    def key(self) -> tuple[str, str, str]:
        """What tells a point from the others: its Zestfile, its task and its label."""
        return (self.zestfile, self.task, self.label)


class Failure(NamedTuple):
    """A failed run that stopped a test, and how much of its report the test shows."""

    failed: FailedRun
    """The run that failed."""
    chain: tuple[str, ...] = ()
    """The tasks from the test down to the task of the failed run, not including the failed run. Empty when the
    test's own run failed."""
    log: str = ""
    """The end of the failed run's log; empty when the report is `repeated`."""
    repeated: bool = False
    """Whether the failure's full report is with an earlier result of the same session."""


class ItemResult(NamedTuple):
    """How one point ended, as facts for the plugin to word."""

    verdict: Verdict
    cached: bool = False
    """Whether the run was found up to date or restored instead of run."""
    duration: float = 0.0
    """The seconds the run took; 0 for a cached run."""
    failures: tuple[Failure, ...] = ()
    """The runs that failed and stopped the test, in the order they failed."""
    message: str = ""
    """What stopped the test, when no run of it failed, or what skipped it."""


FailureKey = tuple[str, str, str, tuple[tuple[str, Encoded], ...]]
"""Identifies a failed run across Zestfiles: task, rerun directory, rerun task name and values."""


def _failure_key(failure: Failure) -> FailureKey:
    """Tell which failed run a failure is about, so the session shows each one in full once.

    Args:
        failure: The failure.

    Returns:
        The failed run's task, the directory and name its rerun command uses (which tell same-named tasks of
        different Zestfiles apart), and its values.
    """
    return (failure.failed.task, failure.failed.rerun.directory, failure.failed.rerun.task, failure.failed.own)


def decided(result: ItemResult, shown: set[FailureKey]) -> ItemResult:
    """Decide which failures of a result are references to an earlier report, and remember the ones shown in full.

    Args:
        result: A result whose failures all carry their log and aren't marked repeated.
        shown: The failed runs the session has shown in full. This adds the ones `result` shows in full.

    Returns:
        The result, where a failure of an already shown run is marked repeated and has no log.
    """
    failures = []
    for failure in result.failures:
        key = _failure_key(failure)
        again = key in shown
        shown.add(key)
        failures.append(failure._replace(repeated=True, log="") if again else failure)
    return result._replace(failures=tuple(failures))


class _Command:
    """The command line of a pytest run: the tasks to run and the flags that decide how."""

    def __init__(self, tasks: list[tuple[str | None, str]], flags: frozenset[str]) -> None:
        """Make a command line.

        Args:
            tasks: The tasks, as (directory of the Zestfile or None for the nearest one, name).
            flags: The keys of the flags that are given.
        """
        self.tasks = tasks
        self.values: list[tuple[str, str]] = []
        self.passthrough: list[str] = []
        self._flags = flags

    def flag(self, key: str) -> bool:
        """Say whether a flag is given.

        Args:
            key: The flag's key in the flag table.

        Returns:
            True when it is given.
        """
        return key in self._flags

    def value(self, key: str) -> str | None:
        """Give the text of a flag that takes a value.

        Args:
            key: The flag's key in the flag table.

        Returns:
            None: a pytest run gives no flag a value.
        """
        return None


def python_warning(text: str) -> None:
    """Show a warning through Python's `warnings`, as a session does when its caller gives no other way.

    Args:
        text: The warning.
    """
    warnings.warn(text, UserWarning, stacklevel=2)


class _Quiet:
    """A terminal that shows nothing. It hands warnings to the session's caller and keeps failures as facts."""

    def __init__(self, warn: Callable[[str], None]) -> None:
        """Start with no failures.

        Args:
            warn: Receives each warning the invocation or one of its runs gives.
        """
        self.failures: list[FailedRun] = []
        self._warn = warn

    def warning(self, text: str) -> None:
        """Hand a warning to the session's caller.

        Args:
            text: The warning.
        """
        self._warn(text)

    def run_started(
        self, run_id: str, task: str, own: Sequence[tuple[str, Encoded]], named: bool, terminal: bool = False
    ) -> None:
        """Ignore a run that begins.

        Args:
            run_id: The run's id.
            task: The task's name.
            own: The values the run receives.
            named: Whether the command line named the run's task.
            terminal: Whether the run has the terminal.
        """

    def record(self, run_id: str, record: LogRecord) -> None:
        """Hand on the warnings a run gives, and ignore the rest of its log.

        Args:
            run_id: The run that wrote the record.
            record: The record.
        """
        if record.kind == LogKind.WARNING:
            self.warning(record.data.decode(errors="replace"))

    def run_ended(self, run_id: str, failed: bool) -> None:
        """Ignore a run that ended.

        Args:
            run_id: The run.
            failed: Whether it failed.
        """

    def run_failed(self, failure: FailedRun) -> None:
        """Keep a failure.

        Args:
            failure: The failed run and what it blocked.
        """
        self.failures.append(failure)

    def run_restored(self, task: str, own: Sequence[tuple[str, Encoded]], started: float, saved: float) -> None:
        """Ignore a restored run.

        Args:
            task: The task's name.
            own: The values the run receives.
            started: When the original run started.
            saved: The seconds the restore saved.
        """

    def not_run(self, chain: str) -> None:
        """Ignore a requested task that couldn't run.

        Args:
            chain: The task and what it depends on, worded as a chain.
        """

    def text(self, text: str) -> None:
        """Ignore text for the standard output.

        Args:
            text: The text.
        """


def label_of(spec: TaskSpec, run: Run) -> str:
    """Name the point of a run: the values of the parameters its task sweeps over.

    Args:
        spec: The run's task.
        run: The run.

    Returns:
        The `name=value` pairs joined by commas, in the order of the task's parameters; empty when the task
        sweeps nothing. A line break in a value is written as backslash and `n`, so that a point's ID is one line.
    """
    swept = {slot.name for slot in spec.params if slot.sweep is not None}
    pairs = (f"{name}={encoded.text}" for name, encoded in run.own if name in swept)
    return ",".join(pairs).replace("\n", "\\n").replace("\r", "\\r")


def unique_labels(labels: Sequence[str]) -> list[str]:
    """Tell apart the points of a task whose values read the same, as pytest does for parametrized tests.

    Args:
        labels: The labels of one task's runs, in order.

    Returns:
        The labels, where each one that occurs more than once has `_0`, `_1` and so on added in order.
    """
    counts = Counter(labels)
    seen: Counter[str] = Counter()
    unique = []
    for label in labels:
        if counts[label] > 1:
            unique.append(f"{label}_{seen[label]}")
            seen[label] += 1
        else:
            unique.append(label)
    return unique


@contextlib.contextmanager
def isolated_imports() -> Generator[None]:
    """Keep the modules a Zestfile imports from reaching other code in the same process.

    A Zestfile's directory goes on `sys.path` while it loads, so its helper modules can be imported. On leaving,
    `sys.path` is what it was, and the modules that were imported from the directories added to it are forgotten.
    A project's helper modules then don't shadow another project's. A directory that was already on `sys.path`
    before the Zestfile loaded isn't covered. Modules outside the added directories, such as installed
    packages, stay. The Zestfiles' own modules stay.

    Yields:
        Nothing.
    """
    path = list(sys.path)
    modules = set(sys.modules)
    try:
        yield
    finally:
        added = {os.path.abspath(p) for p in sys.path if p not in path}
        sys.path[:] = path
        for name in [n for n in sys.modules if n not in modules and not n.startswith(importhook.PACKAGE)]:
            if _import_directory(sys.modules.get(name.partition(".")[0])) in added:
                sys.modules.pop(name, None)


def _import_directory(module: types.ModuleType | None) -> str | None:
    """Find the `sys.path` entry a top-level module was imported from.

    Args:
        module: A top-level module, or None when it isn't loaded.

    Returns:
        The directory that holds the module's file, or that holds its package; None for a module with no file.
    """
    where = getattr(module, "__file__", None)
    if not where:
        return None
    where = os.path.abspath(where)
    if os.path.basename(where).startswith("__init__."):
        where = os.path.dirname(where)
    return os.path.dirname(where)


def marks_of(decl: TaskDecl) -> tuple[Mark, ...]:
    """Collect the marks on a task.

    Args:
        decl: The task.

    Returns:
        The marks `zest.mark` recorded, then those `@pytest.mark` stored on the task or on its function.
    """
    stored = [*getattr(decl, "pytestmark", ()), *getattr(decl.fn, "pytestmark", ())]
    return (*decl.marks, *(Mark(m.name, tuple(m.args), tuple(m.kwargs.items())) for m in stored))


class _Watch:
    """Matches the runs of a graph to the points pytest selected and reports each point once, when it ends.

    A point whose own run fails is reported at once. A point that needs failed runs waits until every run it needs
    has ended or can't run any more, so that the report names all the failures that stopped it.
    """

    def __init__(
        self,
        points: Sequence[Point],
        report: Callable[[Point, ItemResult], None],
        shown: set[FailureKey],
    ) -> None:
        """Watch for the outcomes of some points.

        Args:
            points: The selected points, in pytest's order.
            report: Called with each point's result as soon as it is known.
            shown: The failed runs the session has shown in full; each is shown in full once.
        """
        self._points = {point.key: point for point in points}
        self._report = report
        self._shown = shown
        self._runs: dict[RunId, Point] = {}
        self._requests: dict[tuple[str, str, str], RunId] = {}
        self._vanished: set[tuple[str, str, str]] = set()
        self._done: set[tuple[str, str, str]] = set()
        self._logs: dict[RunId, bytearray] = {}
        self._ended: set[RunId] = set()
        self._dead: set[RunId] = set()
        self._waiting: dict[tuple[str, str, str], list[Failure]] = {}
        self._unattached: list[Failure] = []

    def choose(self, zestfiles: Zestfiles, graph: Graph) -> list[RunId]:
        """Pick the requested runs from the runs of the selected tasks.

        A selected point that the graph has no run for is left to `settle`: the values a source gives can differ
        between collection and the run.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph of every run of the selected tasks.

        Returns:
            The run of each selected point that the graph has, in pytest's order.
        """
        by_task: dict[tuple[str, str], list[tuple[RunId, str]]] = {}
        for run_id in graph.requested:
            run = graph.runs[run_id]
            spec = zestfiles.specs[run.task]
            by_task.setdefault((spec.locator.zestfile, spec.name), []).append((run_id, label_of(spec, run)))
        found: dict[tuple[str, str, str], RunId] = {}
        for (zestfile, task), runs in by_task.items():
            for (run_id, _), label in zip(runs, unique_labels([label for _, label in runs]), strict=True):
                if (zestfile, task, label) in self._points:
                    found[(zestfile, task, label)] = run_id
        self._requests = found
        self._runs = {run_id: self._points[key] for key, run_id in found.items()}
        self._vanished = {key for key in self._points if key not in found}
        return [found[key] for key in self._points if key in found]

    def record(self, run_id: RunId, record: LogRecord) -> None:
        """Keep the end of what a run writes, for the report of its failure.

        Args:
            run_id: The run that wrote the record.
            record: The record.
        """
        if record.kind not in (LogKind.STDOUT, LogKind.STDERR):
            return
        data = self._logs.setdefault(run_id, bytearray())
        data += record.data
        del data[:-LOG_TAIL_BYTES]

    def passed(self, graph: Graph, run_id: RunId, envelope: ResultEnvelope) -> None:
        """Report a point whose run succeeded, and the points that were waiting for this run.

        Args:
            graph: The graph the run belongs to.
            run_id: The run that finished.
            envelope: Its result.
        """
        self._logs.pop(run_id, None)
        self._ended.add(run_id)
        point = self._runs.get(run_id)
        if point is not None and point.key not in self._done:
            self._finish(
                point, ItemResult(Verdict.PASSED, envelope.restored, 0.0 if envelope.restored else envelope.duration)
            )
        self._release(graph)

    def failed(
        self, graph: Graph, run_id: RunId, failure: FailedRun, names: Callable[[list[RunId]], tuple[str, ...]]
    ) -> None:
        """Take in a failed run: its own point is reported now, and the points that need it when they can be.

        A failure that no selected point needs is kept for `settle`.

        Args:
            graph: The graph the run belongs to.
            run_id: The failed run.
            failure: What is known about the failure.
            names: Names the tasks of a chain of runs, leaving out its last run.
        """
        log = bytes(self._logs.pop(run_id, b"")).decode(errors="replace")
        self._mark_dead(graph, run_id)
        attached = False
        for chain in graph.chains(run_id):
            point = self._runs.get(chain[0])
            if point is None or point.key in self._done:
                continue
            attached = True
            if chain[0] == run_id:
                self._finish(point, ItemResult(Verdict.FAILED, failures=(Failure(failure, (), log),)))
            else:
                self._waiting.setdefault(point.key, []).append(Failure(failure, names(chain), log))
        if not attached:
            self._unattached.append(Failure(failure, (), log))
        self._release(graph)

    def settle(self, message: str) -> None:
        """Report every point that has no outcome yet as an error.

        A point that was waiting for runs gets the failures it has. A failure that no point needed goes to every
        point left, which shows it in full once.

        Args:
            message: Why they didn't run.
        """
        for key, point in self._points.items():
            if key in self._done:
                continue
            if key in self._vanished and not self._unattached:
                text = (
                    f"`{point.task}` isn't one of the test's points: the source it sweeps over gave other "
                    "values than when pytest collected it. Run pytest again"
                )
            else:
                text = message
            failures = (*self._waiting.pop(key, ()), *self._unattached)
            self._finish(point, ItemResult(Verdict.ERROR, failures=failures, message=text))

    def _mark_dead(self, graph: Graph, run_id: RunId) -> None:
        """Note that a run failed, and that the runs that need it, directly or through others, can't run.

        Args:
            graph: The graph the run belongs to.
            run_id: The failed run.
        """
        dead = {run_id}
        dead |= graph.dependants(dead)
        grew = True
        while grew:
            grew = False
            for node in graph.deferred.values():
                if node.consumer not in dead and any(producer in dead for _, producer in node.awaiting):
                    dead.add(node.consumer)
                    dead |= graph.dependants({node.consumer})
                    grew = True
        self._dead |= dead

    def _release(self, graph: Graph) -> None:
        """Report the waiting points that need nothing more to end.

        Args:
            graph: The graph the runs belong to.
        """
        for key in list(self._waiting):
            if key in self._done:
                del self._waiting[key]
            elif not self._outstanding(graph, self._requests[key]):
                self._finish(self._points[key], ItemResult(Verdict.ERROR, failures=tuple(self._waiting.pop(key))))

    def _outstanding(self, graph: Graph, run_id: RunId) -> bool:
        """Say whether a run needs another run that may still end.

        Args:
            graph: The graph the run belongs to.
            run_id: The run.

        Returns:
            True when a run it needs, directly or through others, hasn't finished and isn't blocked by a failure.
        """
        seen: set[RunId] = set()
        todo = [run_id]
        while todo:
            for edge in graph.edges.get(todo.pop(), ()):
                producers = list(edge.producers)
                node = graph.deferred.get(edge.node) if edge.node is not None else None
                if node is not None:
                    producers.extend(producer for _, producer in node.awaiting)
                for producer in producers:
                    if producer in seen:
                        continue
                    seen.add(producer)
                    if producer not in self._ended and producer not in self._dead:
                        return True
                    todo.append(producer)
        return False

    def _finish(self, point: Point, result: ItemResult) -> None:
        """Report a point once.

        Args:
            point: The point.
            result: How it ended.
        """
        self._done.add(point.key)
        self._report(point, decided(result, self._shown))


class _ItemEvents(RunEvents):
    """Event sink that tells a `_Watch` about the runs that finish and fail, besides what `RunEvents` does."""

    def __init__(self, base: RunEvents, watch: _Watch) -> None:
        """Wrap the events of a graph.

        Args:
            base: The events to copy the graph, the planner and the rest from.
            watch: Told about the outcome of each run.
        """
        super().__init__(
            base.zestfiles, base.graph, base.args, base.console, base.workspace, base.planner, base.outcome, base.typed
        )
        self._watch = watch

    def record(self, run_id: RunId, record: LogRecord) -> None:
        """Keep the record for the watch, then pass it on.

        Args:
            run_id: The run that wrote the record.
            record: The record.
        """
        self._watch.record(run_id, record)
        super().record(run_id, record)

    def finished(self, run_id: RunId, envelope: ResultEnvelope) -> None:
        """Take in a finished run, and report the point it is when it succeeded.

        Args:
            run_id: The run.
            envelope: Its result.
        """
        super().finished(run_id, envelope)
        if envelope.status == protocol.Status.OK:
            self._watch.passed(self.graph, run_id, envelope)

    def failed(self, run_id: RunId, error: protocol.ErrorInfo) -> None:
        """Report the points that a failed run decides, instead of showing the failure.

        Args:
            run_id: The run.
            error: What the failure reported.
        """
        failure = self.failure_of(run_id, error)
        if failure is not None:
            self._watch.failed(self.graph, run_id, failure, self._names)


class _PytestRunner(Runner):
    """A runner whose graphs report to a `_Watch`."""

    def __init__(
        self,
        zestfiles: Zestfiles,
        args: CommandLine,
        console: Terminal,
        workspace: Workspace,
        outcome: Outcome,
        watch: _Watch,
    ) -> None:
        """Prepare to run graphs.

        Args:
            zestfiles: The loaded Zestfiles.
            args: The command line.
            console: Where warnings go.
            workspace: The project's `.zest/` and the executors.
            outcome: Set to failed when a source or task fails.
            watch: Told about each run that finishes or fails.
        """
        super().__init__(zestfiles, args, console, workspace, outcome)
        self._watch = watch

    def _parts(self, graph: Graph, typed: Mapping[str, str], demands: Demands) -> tuple[Planner, RunEvents]:
        """Make the planner and the event sink for one run of the scheduler over `graph`.

        Args:
            graph: The graph the scheduler runs.
            typed: The requested tasks as typed, by task key.
            demands: What each run of the graph uses.

        Returns:
            The planner and the event sink, which reports to the watch.
        """
        planner, events = super()._parts(graph, typed, demands)
        return planner, _ItemEvents(events, self._watch)


class _PytestInvocation(Invocation):
    """One run of the selected points as the requested runs of a graph."""

    def __init__(
        self, args: CommandLine, console: Terminal, project: Project, points: Sequence[Point], watch: _Watch
    ) -> None:
        """Prepare to run points.

        Args:
            args: The command line, which names the points' tasks.
            console: Where warnings go.
            project: The project the points are in.
            points: The points to run.
            watch: Told about the outcome of each point.
        """
        super().__init__(args, console, project)
        self._watch = watch
        self._points = points

    def run_points(self) -> None:
        """Run the points and report each one's outcome to the watch.

        A point whose run is neither finished nor failed when the invocation ends is reported as an error, with
        the message of the error that ended the invocation when there is one.

        Raises:
            KeyboardInterrupt: The user interrupted the run.
        """
        message = "it didn't run because a run before it failed"
        try:
            with isolated_imports(), self._workspace() as workspace:
                self.start(workspace)
                zestfiles = self.load()
                runner = _PytestRunner(zestfiles, self.args, self.console, workspace, self.outcome, self._watch)
                built = self._build_unless_failed(zestfiles, runner)
                if built is not None:
                    runner.execute(built)
        except (ZestError, StateError) as e:
            message = str(e)
        self._watch.settle(message)

    def build(self, zestfiles: Zestfiles, runner: Runner) -> Built:
        """Expand the selected points into a graph and check it.

        Args:
            zestfiles: The loaded Zestfiles.
            runner: Evaluates the sources.

        Returns:
            The graph, whose requested runs are the selected points.

        Raises:
            RunFailed: A source that a sweep needs fails.
            UsageError: A value or name that no task takes.
            CheckError: A structural error in the graph, a failed output or read check, or a run that uses more of
                a resource than a pool or every executor can give.
        """
        return graphing.expand_graph(
            zestfiles,
            self.args,
            self.console,
            self.outcome,
            Evaluate.ALL,
            lambda: runner,
            zestfiles.placement.offers(),
            keep=lambda graph: self._watch.choose(zestfiles, graph),
        )


class _Sweeps:
    """Evaluates the sources that tests sweep over, for every test of one Zestfile.

    The worker starts when the first source is evaluated, and a source that more than one test sweeps over is
    evaluated once, whether it passes or fails.
    """

    def __init__(self, cleanup: contextlib.ExitStack, zestfiles: Zestfiles, console: _Quiet) -> None:
        """Prepare to evaluate sources.

        Args:
            cleanup: Closes the workspace when the Zestfile's tests are all listed.
            zestfiles: The loaded Zestfiles.
            console: Keeps the failures of the sources.
        """
        self._cleanup = cleanup
        self._zestfiles = zestfiles
        self._console = console
        self._results: dict[RunId, ResultEnvelope] = {}
        self._failures: dict[RunId, FailedRun] = {}
        self.stopped: list[FailedRun] = []
        """The failures of the sources that stopped the expansion in progress, the last one first to be told."""

    @functools.cached_property
    def _runner(self) -> Runner:
        """The runner on the Zestfile's workspace, made on first use."""
        zestfiles = self._zestfiles
        workspace = self._cleanup.enter_context(
            Workspace(zestfiles.project.root, local_capacity(zestfiles.settings), zestfiles.settings.cache_size())
        )
        return Runner(zestfiles, _Command([], frozenset({"where"})), self._console, workspace, Outcome())

    def sweep(self, expander: Expander, waiting: Awaiting, typed: Mapping[str, str], evaluation: Evaluation) -> bool:
        """Evaluate the source a task sweeps one of its own parameters over, unless an earlier task did.

        Args:
            expander: The expander that is waiting for the source.
            waiting: Which run waits for which source.
            typed: The requested tasks as typed, by task key.
            evaluation: Where the evaluated results are kept.

        Returns:
            False when the source fails; its failure is then the last of `stopped`.

        Raises:
            SweepNeedsTask: The source needs a task, which hasn't run.
            UsageError: The source's result can't be swept over.
        """
        evaluation.results.update(self._results)
        before = len(self._console.failures)
        swept = self._runner.sweep(expander, waiting, typed, evaluation)
        self._results.update(evaluation.results)
        if not swept:
            if len(self._console.failures) > before:
                self._failures[waiting.producer] = self._console.failures[-1]
            if waiting.producer in self._failures:
                self.stopped.append(self._failures[waiting.producer])
        return swept

    def evaluate(
        self, expander: Expander, graph: Graph, typed: Mapping[str, str], evaluation: Evaluation, growth: Growth
    ) -> None:
        """Evaluate every source that needs no task, which listing the tests doesn't ask for.

        Args:
            expander: The expander of the graph.
            graph: The graph, which grows as fan-outs expand.
            typed: The requested tasks as typed, by task key.
            evaluation: Where the evaluated results are kept.
            growth: Checks the runs a fan-out adds.
        """
        self._runner.evaluate(expander, graph, typed, evaluation, growth)


class PytestSession:
    """The tests of one project root: lists them for pytest and runs the ones pytest selects."""

    def __init__(self, root: str, cwd: str, rerun: bool, warn: Callable[[str], None] = python_warning) -> None:
        """Start a session.

        Args:
            root: The project root, which owns `.zest/`.
            cwd: The directory pytest was started in. Rerun commands name tasks relative to it.
            rerun: Run every selected test and what it needs again instead of using the cache.
            warn: Receives each warning that collecting or running the tests gives. The default shows it through
                Python's `warnings`.
        """
        self.root = root
        self.cwd = cwd
        self.rerun = rerun
        self._console = _Quiet(warn)
        self._problems: dict[tuple[str, str, str], ItemResult] = {}
        self._shown: set[FailureKey] = set()

    def collect(self, zestfile: str) -> list[Point]:
        """List the tests of a Zestfile, one for each run of each `@test` task it defines.

        A test that sweeps one of its own parameters has a point for each value, and a test that depends on a
        fan-out is one point. Sources that a test sweeps over are evaluated, which starts a worker that the tests
        of the Zestfile share. A task whose runs can't be listed, because the values it sweeps over come from a
        task, is one point that reports an error when it is selected.

        Tests that the Zestfile includes from another Zestfile aren't listed.

        Args:
            zestfile: The absolute path of the Zestfile.

        Returns:
            The points, in the order the Zestfile defines the tasks.

        Raises:
            UsageError: The Zestfile can't be loaded, or two of a task's runs can't be told apart.
        """
        nearest = self._nearest()
        project = Project(self.cwd, nearest, self.root)
        directory = None if zestfile == nearest else loading.relative(os.path.dirname(zestfile), self.cwd)
        with isolated_imports():
            command = _Command([] if directory is None else [(directory, "")], frozenset())
            zestfiles = loading.load(project, command, loading.project_settings(project, command))
            points: list[Point] = []
            with contextlib.ExitStack() as cleanup:
                sweeps = _Sweeps(cleanup, zestfiles, self._console)
                for spec in zestfiles.public[zestfile].values():
                    if spec.flags & ir.Flag.TEST and spec.locator.zestfile == zestfile:
                        _, decl = zestfiles.callbacks.tasks[spec.table_key]
                        points.extend(self._points_of(zestfiles, spec, directory, marks_of(decl), sweeps))
        return points

    def run(self, points: Sequence[Point], report: Callable[[Point, ItemResult], None]) -> None:
        """Run points as the requested runs of one invocation.

        The runs execute with Zest's own scheduling, parallelism and executors. Each point is reported as soon as
        its outcome is known. An error that stops the invocation is reported as the outcome of every point that
        has none yet. A failed run is shown in full with the first point reported that it stopped, and the other
        points refer to that report.

        Args:
            points: The points of this session's project root to run, in the order pytest selected them.
            report: Called with each point and its result, on the thread that calls `run`. It may raise to stop
                the run, and the exception then passes through.

        Raises:
            KeyboardInterrupt: The user interrupted the run.
        """
        runnable = []
        for point in points:
            if point.key in self._problems:
                report(point, decided(self._problems[point.key], self._shown))
            else:
                runnable.append(point)
        if not runnable:
            return
        project = Project(self.cwd, self._nearest(), self.root)
        tasks = list(
            dict.fromkeys(
                (
                    None if p.zestfile == project.zestfile else loading.relative(os.path.dirname(p.zestfile), self.cwd),
                    p.task,
                )
                for p in runnable
            )
        )
        flags = {"keep_going"} | ({"rerun"} if self.rerun else set())
        command = _Command(tasks, frozenset(flags))
        watch = _Watch(runnable, report, self._shown)
        invocation = _PytestInvocation(command, self._console, project, runnable, watch)
        invocation.run_points()

    def _nearest(self) -> str | None:
        """Find the nearest Zestfile to the working directory, when it belongs to this project root.

        Returns:
            Its path; None when there is none or it belongs to another project root.
        """
        nearest = locate.nearest_zestfile(self.cwd)
        return nearest if nearest is not None and locate.project_root(nearest) == self.root else None

    def _points_of(
        self, zestfiles: Zestfiles, spec: TaskSpec, directory: str | None, marks: tuple[Mark, ...], sweeps: _Sweeps
    ) -> list[Point]:
        """List the points of one test task.

        Args:
            zestfiles: The loaded Zestfiles.
            spec: The task.
            directory: The directory of the task's Zestfile as a command line gives it; None when it is the nearest
                Zestfile.
            marks: The task's marks.
            sweeps: Evaluates the sources the task sweeps over, sharing results with the other tasks.

        Returns:
            One point for each run; one point without a label when the runs can't be listed.

        Raises:
            UsageError: Two runs of the task can't be told apart.
        """
        command = _Command([(directory, spec.name)], frozenset({"where"}))
        outcome = Outcome()
        sweeps.stopped.clear()
        try:
            built = graphing.expand_graph(zestfiles, command, self._console, outcome, Evaluate.SWEEPS, lambda: sweeps)
        except (ZestError, StateError) as e:
            return [self._problem(spec, marks, self._stopped(spec, e, sweeps))]
        if built.evaluation.unknown:
            ((_, producer),) = built.evaluation.unknown
            message = (
                f"the points of `{spec.name}` can't be known until `{producer}` has run\n"
                "a test can sweep its own parameter only over a source that needs no task"
            )
            return [self._problem(spec, marks, ItemResult(Verdict.ERROR, message=message))]
        runs = [built.graph.runs[run_id] for run_id in built.graph.requested]
        labels = unique_labels([label_of(spec, run) for run in runs])
        if len(set(labels)) != len(labels):
            raise UsageError(f"the runs of `{spec.name}` can't be told apart by the values they sweep over")
        return [Point(self.root, spec.locator.zestfile, spec.name, label, marks) for label in labels]

    def _stopped(self, spec: TaskSpec, error: ZestError | StateError, sweeps: _Sweeps) -> ItemResult:
        """Describe why the runs of a task couldn't be listed.

        Args:
            spec: The task.
            error: What stopped the expansion.
            sweeps: Evaluated the sources the task sweeps over.

        Returns:
            An error that names the source whose failure stopped the expansion, when one failed.
        """
        if sweeps.stopped:
            return ItemResult(Verdict.ERROR, failures=(Failure(sweeps.stopped[-1], (spec.name,)),), message=str(error))
        return ItemResult(Verdict.ERROR, message=str(error))

    def _problem(self, spec: TaskSpec, marks: tuple[Mark, ...], result: ItemResult) -> Point:
        """Make the one point of a task whose runs can't be listed, and remember what to report for it.

        Args:
            spec: The task.
            marks: The task's marks.
            result: What to report when the point is selected.

        Returns:
            The point.
        """
        point = Point(self.root, spec.locator.zestfile, spec.name, "", marks)
        self._problems[point.key] = result
        return point
