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
import warnings
from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from typing import NamedTuple

from zest.core import ir
from zest.core.encoding import Encoded
from zest.core.errors import ZestError
from zest.core.graph import Graph, Run
from zest.core.ir import RunId, TaskSpec
from zest.exec import protocol
from zest.exec.protocol import ResultEnvelope
from zest.frontend import locate
from zest.frontend.declarations import Mark, TaskDecl
from zest.session import graphing, loading
from zest.session.demands import Demands
from zest.session.events import RunEvents
from zest.session.graphing import Built, Evaluate, Outcome, SourceEvaluator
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
    Empty for a task with a single run."""
    marks: tuple[Mark, ...]
    """The marks of the task: those `zest.mark` recorded, then those `@pytest.mark` stored on it."""

    @property
    def key(self) -> tuple[str, str, str]:
        """What tells a point from the others: its Zestfile, its task and its label."""
        return (self.zestfile, self.task, self.label)


class ItemResult(NamedTuple):
    """How one point ended, as facts for the plugin to word."""

    verdict: Verdict
    cached: bool = False
    """Whether the run was found up to date or restored instead of run."""
    duration: float = 0.0
    """The seconds the run took; 0 for a cached run."""
    failed: FailedRun | None = None
    """The run that failed, when a run did."""
    chain: tuple[str, ...] = ()
    """The tasks from this test down to the task of the failed run, not including the failed run. Empty when the
    test's own run failed."""
    repeated: bool = False
    """Whether the failed run's full report is with an earlier result of the same session."""
    log: str = ""
    """The end of the failed run's log; empty when the report is `repeated`."""
    message: str = ""
    """What stopped the test, when no run of it failed."""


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


class _Quiet:
    """A terminal that shows nothing. It passes warnings to Python's warning system and keeps failures as facts."""

    def __init__(self) -> None:
        """Start with no failures."""
        self.failures: list[FailedRun] = []

    def warning(self, text: str) -> None:
        """Show a warning through `warnings`.

        Args:
            text: The warning.
        """
        warnings.warn(text, UserWarning, stacklevel=2)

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
        """Ignore a log record.

        Args:
            run_id: The run that wrote the record.
            record: The record.
        """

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
        sweeps nothing.
    """
    swept = {slot.name for slot in spec.params if slot.sweep is not None}
    return ",".join(f"{name}={encoded.text}" for name, encoded in run.own if name in swept)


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
    """Matches the runs of a graph to the points pytest selected and reports each point once, when it ends."""

    def __init__(self, points: Sequence[Point], report: Callable[[Point, ItemResult], None]) -> None:
        """Watch for the outcomes of some points.

        Args:
            points: The selected points, in pytest's order.
            report: Called with each point's result as soon as it is known.
        """
        self._points = {point.key: point for point in points}
        self._report = report
        self._runs: dict[RunId, Point] = {}
        self._done: set[tuple[str, str, str]] = set()
        self._logs: dict[RunId, bytearray] = {}

    def choose(self, zestfiles: Zestfiles, graph: Graph) -> list[RunId]:
        """Pick the requested runs from the runs of the selected tasks.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph of every run of the selected tasks.

        Returns:
            The run of each selected point that the graph has, in pytest's order.
        """
        found: dict[tuple[str, str, str], RunId] = {}
        for run_id in graph.requested:
            run = graph.runs[run_id]
            spec = zestfiles.specs[run.task]
            key = (spec.locator.zestfile, spec.name, label_of(spec, run))
            if key in self._points:
                found[key] = run_id
        self._runs = {run_id: self._points[key] for key, run_id in found.items()}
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

    def passed(self, run_id: RunId, envelope: ResultEnvelope) -> None:
        """Report a point whose run succeeded.

        Args:
            run_id: The run that finished.
            envelope: Its result.
        """
        self._logs.pop(run_id, None)
        point = self._runs.get(run_id)
        if point is not None:
            self._finish(
                point, ItemResult(Verdict.PASSED, envelope.restored, 0.0 if envelope.restored else envelope.duration)
            )

    def failed(
        self, graph: Graph, run_id: RunId, failure: FailedRun, names: Callable[[list[RunId]], tuple[str, ...]]
    ) -> None:
        """Report the points that a failed run decides: its own and those that need it.

        The first point of the failure gets the full report; the other points get a reference to it.

        Args:
            graph: The graph the run belongs to.
            run_id: The failed run.
            failure: What is known about the failure.
            names: Names the tasks of a chain of runs, leaving out its last run.
        """
        log = bytes(self._logs.pop(run_id, b"")).decode(errors="replace")
        chains = [chain for chain in graph.chains(run_id) if chain[0] in self._runs]
        chains.sort(key=lambda chain: chain[0] != run_id)  # the failed run's own point has the full report
        shown = False
        for chain in chains:
            point = self._runs[chain[0]]
            if point.key in self._done:
                continue
            own = chain[0] == run_id
            result = ItemResult(
                Verdict.FAILED if own else Verdict.ERROR,
                failed=failure,
                chain=() if own else names(chain),
                repeated=shown,
                log="" if shown else log,
            )
            shown = True
            self._finish(point, result)

    def settle(self, message: str) -> None:
        """Report every point that has no outcome yet as an error.

        Args:
            message: Why they didn't run.
        """
        for point in self._points.values():
            if point.key not in self._done:
                self._finish(point, ItemResult(Verdict.ERROR, message=message))

    def _finish(self, point: Point, result: ItemResult) -> None:
        """Report a point once.

        Args:
            point: The point.
            result: How it ended.
        """
        self._done.add(point.key)
        self._report(point, result)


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
            self._watch.passed(run_id, envelope)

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
            with self._workspace() as workspace:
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


class PytestSession:
    """The tests of one project root: lists them for pytest and runs the ones pytest selects."""

    def __init__(self, root: str, cwd: str, rerun: bool) -> None:
        """Start a session.

        Args:
            root: The project root, which owns `.zest/`.
            cwd: The directory pytest was started in. Rerun commands name tasks relative to it.
            rerun: Run every selected test and what it needs again instead of using the cache.
        """
        self.root = root
        self.cwd = cwd
        self.rerun = rerun
        self._console = _Quiet()
        self._problems: dict[tuple[str, str, str], ItemResult] = {}

    def collect(self, zestfile: str) -> list[Point]:
        """List the tests of a Zestfile, one for each run of each `@test` task it defines.

        A test that sweeps one of its own parameters has a point for each value, and a test that depends on a
        fan-out is one point. Sources that a test sweeps over are evaluated, which starts a worker. A task whose
        runs can't be listed, because the values it sweeps over come from a task, is one point that reports an
        error when it is selected.

        Tests that the Zestfile includes from another Zestfile aren't listed.

        Args:
            zestfile: The absolute path of the Zestfile.

        Returns:
            The points, in the order the Zestfile defines the tasks.

        Raises:
            UsageError: The Zestfile can't be loaded.
        """
        project = Project(self.cwd, zestfile, self.root)
        command = _Command([], frozenset())
        zestfiles = loading.load(project, command, loading.project_settings(project, command))
        points: list[Point] = []
        for spec in zestfiles.default_specs().values():
            if spec.flags & ir.Flag.TEST and spec.locator.zestfile == zestfile:
                _, decl = zestfiles.callbacks.tasks[spec.table_key]
                points.extend(self._points_of(zestfiles, spec, marks_of(decl)))
        return points

    def run(self, points: Sequence[Point], report: Callable[[Point, ItemResult], None]) -> None:
        """Run points as the requested runs of one invocation.

        The runs execute with Zest's own scheduling, parallelism and executors. Each point is reported as soon as
        its outcome is known. An error that stops the invocation is reported as the outcome of every point that
        has none yet.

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
                report(point, self._problems[point.key])
            else:
                runnable.append(point)
        if not runnable:
            return
        project = Project(self.cwd, self._nearest(), self.root)
        tasks = list(
            dict.fromkeys(
                (
                    None if p.zestfile == project.zestfile else os.path.relpath(os.path.dirname(p.zestfile), self.cwd),
                    p.task,
                )
                for p in runnable
            )
        )
        flags = {"keep_going"} | ({"rerun"} if self.rerun else set())
        command = _Command(tasks, frozenset(flags))
        invocation = _PytestInvocation(command, self._console, project, runnable, _Watch(runnable, report))
        invocation.run_points()

    def _nearest(self) -> str | None:
        """Find the nearest Zestfile to the working directory, when it belongs to this project root.

        Returns:
            Its path; None when there is none or it belongs to another project root.
        """
        nearest = locate.nearest_zestfile(self.cwd)
        return nearest if nearest is not None and locate.project_root(nearest) == self.root else None

    def _points_of(self, zestfiles: Zestfiles, spec: TaskSpec, marks: tuple[Mark, ...]) -> list[Point]:
        """List the points of one test task.

        Args:
            zestfiles: The loaded Zestfiles, whose nearest Zestfile defines the task.
            spec: The task.
            marks: The task's marks.

        Returns:
            One point for each run; one point without a label when the runs can't be listed.
        """
        command = _Command([(None, spec.name)], frozenset({"where"}))
        outcome = Outcome()
        self._console.failures.clear()
        with contextlib.ExitStack() as cleanup:

            @functools.cache
            def evaluator() -> SourceEvaluator:
                """Start the worker that evaluates sources, on the first call."""
                workspace = cleanup.enter_context(Workspace(self.root, local_capacity(zestfiles.settings)))
                return Runner(zestfiles, command, self._console, workspace, outcome)

            try:
                built = graphing.expand_graph(zestfiles, command, self._console, outcome, Evaluate.SWEEPS, evaluator)
            except (ZestError, StateError) as e:
                return [self._problem(spec, marks, self._stopped(spec, e))]
        if built.evaluation.unknown:
            ((_, producer),) = built.evaluation.unknown
            message = (
                f"the points of `{spec.name}` can't be known until `{producer}` has run\n"
                "a test can sweep its own parameter only over a source that needs no task"
            )
            return [self._problem(spec, marks, ItemResult(Verdict.ERROR, message=message))]
        return [
            Point(self.root, spec.locator.zestfile, spec.name, label_of(spec, built.graph.runs[run_id]), marks)
            for run_id in built.graph.requested
        ]

    def _stopped(self, spec: TaskSpec, error: ZestError | StateError) -> ItemResult:
        """Describe why the runs of a task couldn't be listed.

        Args:
            spec: The task.
            error: What stopped the expansion.

        Returns:
            An error that names the source whose failure stopped the expansion, when one failed.
        """
        failures = self._console.failures
        if failures:
            return ItemResult(Verdict.ERROR, failed=failures[-1], chain=(spec.name,), message=str(error))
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
