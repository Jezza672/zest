"""Runs a graph on the executors: evaluates sources while the graph is built, then executes it.

See wiki Architecture §1, *Lifecycle of an invocation*.

`Runner` gives the scheduler a planner, graph growth and an event sink for the graph it runs, and keeps the
results of the sources it evaluated, for the scheduler to take as done.
"""

import pickle
from collections.abc import Mapping

from zest.core import ir
from zest.core.errors import CheckError, RunFailed, UsageError
from zest.core.expand import Awaiting, Expander
from zest.core.graph import Graph
from zest.core.ir import RunId
from zest.exec import protocol, scheduler
from zest.exec.protocol import ErrorInfo
from zest.exec.scheduler import Scheduler
from zest.session.demands import Demands
from zest.session.events import RunEvents
from zest.session.graphing import Built, Evaluation, FanOut, Growth, Outcome, SweepNeedsTask
from zest.session.items import Pickles, WorkItems
from zest.session.loading import Zestfiles
from zest.session.planning import Forecast, Planner
from zest.session.ports import CommandLine, Terminal
from zest.session.workspace import Workspace


class Runner:
    """Evaluates sources on the local executor and executes graphs on the workspace's executors."""

    def __init__(
        self, zestfiles: Zestfiles, args: CommandLine, console: Terminal, workspace: Workspace, outcome: Outcome
    ) -> None:
        """Prepare to run graphs.

        Args:
            zestfiles: The loaded Zestfiles.
            args: The parsed command line.
            console: Where output, warnings and failures go.
            workspace: The project's `.zest/` and the executors. The first source or task that has to run starts
                the local executor.
            outcome: Set to failed when a source or task fails.
        """
        self.zestfiles = zestfiles
        self.args = args
        self.console = console
        self.workspace = workspace
        self.outcome = outcome
        self._pickles = Pickles(zestfiles.project.cwd)

    def sweep(self, expander: Expander, waiting: Awaiting, typed: Mapping[str, str], evaluation: Evaluation) -> bool:
        """Evaluate the source a task sweeps one of its own parameters over.

        Gives its values to the expander.

        Without `--keep-going` nothing goes on after a failure. With it, a sweep that has no values can't be
        expanded either, so the invocation ends.

        Args:
            expander: The expander that is waiting for the source.
            waiting: Which run waits for which source.
            typed: The requested tasks as typed, by task key.
            evaluation: Where the evaluated results are kept.

        Returns:
            False when the source fails, after reporting it.

        Raises:
            SweepNeedsTask: The source needs a task, which hasn't run.
            UsageError: The source's result can't be swept over.
        """
        graph = expander.graph
        specs = self.zestfiles.specs
        closure = graph.sources_of(waiting.producer, specs)
        name = specs[graph.runs[waiting.producer].task].name
        if closure is None:
            raise SweepNeedsTask(
                f"`{waiting.task}` sweeps `{waiting.param}` over `{name}`, which needs a task, so its values aren't "
                "known before that task runs. Sweep over a source that needs no task, or give the values to "
                "`each(...)` on a `needs` link, where they can wait",
                name,
            )
        if waiting.producer not in evaluation.results:
            planner, events = self._parts(graph, typed, Demands(self.zestfiles, graph))
            planner.refuse_unusable()
            self._run_sources(
                expander,
                planner,
                events,
                FanOut(self.zestfiles, graph),
                closure - evaluation.results.keys(),
                False,
                evaluation,
            )
        found = evaluation.results.get(waiting.producer)
        if found is None or found.status != protocol.Status.OK:
            return False
        got = self.zestfiles.callbacks.result_values(found.value, waiting.task, name, "source")
        if not isinstance(got, list):
            raise UsageError(got.message)
        expander.supply(waiting.producer, got)
        return True

    def evaluate(
        self, expander: Expander, graph: Graph, typed: Mapping[str, str], evaluation: Evaluation, growth: Growth
    ) -> None:
        """Evaluate every source that needs no task, on local workers.

        Expands the fan-outs that wait for them, until nothing more can be evaluated.

        A source that needs a task is left to the scheduler, as the task has to run first. The finished runs
        are kept in `evaluation`, for the scheduler to take as done. A source that fails, or whose result can't
        be fanned out over, is reported and sets `outcome.failed`; it is kept in `evaluation` as failed. Without
        `--keep-going` the step stops there.

        Args:
            expander: The expander of the graph.
            graph: The graph, which grows as fan-outs expand.
            typed: The requested tasks as typed, by task key.
            evaluation: Where the evaluated results are kept.
            growth: Checks the runs a fan-out adds.

        Raises:
            CheckError: A source or a run a fan-out added breaks an output or read check.
        """
        specs = self.zestfiles.specs
        keep_going = self.args.flag("keep_going")
        skipped: set[str] = set()  # fan-outs that can't expand
        planner, events = self._parts(graph, typed, growth.demands)

        planner.refuse_unusable()
        while True:
            todo: set[RunId] = set()
            for run_id in graph.order:
                if specs[graph.runs[run_id].task].kind == ir.Kind.SOURCE and run_id not in evaluation.results:
                    todo.update(graph.sources_of(run_id, specs) or ())
            todo -= evaluation.results.keys()
            todo -= evaluation.unusable
            self._run_sources(expander, planner, events, growth, todo, keep_going, evaluation)
            if self.outcome.failed and not keep_going:
                return
            ready = [
                n
                for n in graph.deferred.values()
                if n.id not in skipped and all(self._ok(evaluation, p) for _, p in n.awaiting)
            ]
            known: dict[RunId, protocol.ResultEnvelope] = {}
            for n in graph.deferred.values():
                if n.id in skipped or n in ready:
                    continue
                found = {
                    p: planner.known_result(p, evaluation.results) for _, p in n.awaiting if not self._ok(evaluation, p)
                }
                if all(v is not None for v in found.values()):
                    known.update({p: v for p, v in found.items() if v is not None})
                    ready.append(n)
            if not ready and not todo:
                return
            for node in ready:
                try:
                    values = growth.fan_out(node, {**evaluation.results, **known})
                    delta = expander.deferred(graph, node.id, values)
                except UsageError as e:
                    skipped.add(node.id)
                    evaluation.unusable.add(node.consumer)
                    error = ErrorInfo("FanOutFailed", str(e), "", True)
                    evaluation.results[node.consumer] = protocol.ResultEnvelope(
                        node.consumer, protocol.Status.FAILED, error=error
                    )
                    events.failed(node.consumer, error)
                    if not keep_going:
                        return
                    continue
                problem = growth.check_added([r.id for r in delta.runs])
                if problem is not None:
                    raise CheckError(problem)
                events.assume({p: known[p] for _, p in node.awaiting if p in known})
            planner.refuse_unusable()

    def execute(self, built: Built) -> int:
        """Run every run of a checked graph that hasn't been evaluated already.

        Shows the results of the sources the command line named.

        Args:
            built: The checked graph.

        Returns:
            The exit code: 0, or `RunFailed.exit_code` when a task or source failed.

        Raises:
            UsageError: A result isn't what a fan-out was planned from.
        """
        specs = self.zestfiles.specs
        planner, events = self._parts(built.graph, built.typed, built.growth.demands)
        planner.refuse_unusable()
        sched = Scheduler(
            built.graph,
            specs,
            built.expander,
            [self.workspace.executor, *self.workspace.farms(self.zestfiles.executors)],
            planner,
            built.growth,
            events,
            keep_going=self.args.flag("keep_going"),
            done=built.evaluation.results,
        )
        summary = sched.run()
        self._show_sources(built.graph, summary)
        return RunFailed.exit_code if self.outcome.failed else 0

    def forecast(self, built: Built) -> dict[RunId, Forecast]:
        """Decide every run of a checked graph the way execution would, without running anything.

        Args:
            built: The checked graph, with the sources evaluated for it.

        Returns:
            What each run of the graph would do.

        Raises:
            UsageError: The key of a run can't be built.
            NotEncodable: A value that counts towards a cache key can't be encoded.
        """
        planner, _ = self._parts(built.graph, built.typed, built.growth.demands)
        return planner.forecast(built.evaluation.results)

    def _parts(self, graph: Graph, typed: Mapping[str, str], demands: Demands) -> tuple[Planner, RunEvents]:
        """Make the planner and the event sink for one run of the scheduler over `graph`.

        Args:
            graph: The graph the scheduler runs.
            typed: The requested tasks as typed, by task key.
            demands: What each run of the graph uses.

        Returns:
            The planner and the event sink, which share the graph and the workspace.
        """
        items = WorkItems(
            self.zestfiles, graph, self.args, self.workspace.layout, self.workspace.id, self._pickles, demands
        )
        planner = Planner(self.zestfiles, graph, self.args, self.console, self.workspace, items, demands)
        events = RunEvents(self.zestfiles, graph, self.args, self.console, self.workspace, planner, self.outcome, typed)
        return planner, events

    def _run_sources(
        self,
        expander: Expander,
        planner: Planner,
        events: RunEvents,
        growth: FanOut,
        todo: set[RunId],
        keep_going: bool,
        evaluation: Evaluation,
    ) -> None:
        """Evaluate source runs that need nothing but each other, one worker at a time.

        The envelopes of the ones that finish, failed or not, are kept in `evaluation`.

        Args:
            expander: The expander of the graph.
            planner: Plans the runs of `todo`.
            events: Receives what happens to them.
            growth: Checks the runs a fan-out adds.
            todo: The source runs to evaluate.
            keep_going: Whether a failure leaves the other runs of `todo` to go on.
            evaluation: Where the evaluated results are kept.

        Raises:
            CheckError: A source's result breaks an output or read check.
        """
        if not todo:
            return
        sched = Scheduler(
            planner.graph,
            self.zestfiles.specs,
            expander,
            [self.workspace.executor],
            planner,
            growth,
            events,
            keep_going=keep_going,
            only=todo,
            done=evaluation.results,
        )
        with events.collecting_check_failures():
            summary = sched.run()
        if events.check_failures:
            raise CheckError("\n".join(events.check_failures))
        for run_id, status in summary.status.items():
            if run_id in summary.results and status in (scheduler.RunStatus.DONE, scheduler.RunStatus.FAILED):
                evaluation.results[run_id] = summary.results[run_id]
            if status != scheduler.RunStatus.DONE:
                evaluation.unusable.add(run_id)

    def _ok(self, evaluation: Evaluation, run_id: RunId) -> bool:
        """Say whether a run finished while sources were evaluated and succeeded.

        Args:
            evaluation: Where the evaluated results are kept.
            run_id: The run.

        Returns:
            True when the run has a result and its status is OK.
        """
        found = evaluation.results.get(run_id)
        return found is not None and found.status == protocol.Status.OK

    def _show_sources(self, graph: Graph, summary: scheduler.Summary) -> None:
        """Print the result of each source the command line named.

        That is one line for each item of a list or tuple, else the text of the result.

        Args:
            graph: The graph that was run.
            summary: What the scheduler reports for it.
        """
        specs = self.zestfiles.specs
        for run_id in graph.requested:
            if (
                specs[graph.runs[run_id].task].kind != ir.Kind.SOURCE
                or summary.status.get(run_id) != scheduler.RunStatus.DONE
            ):
                continue
            envelope = summary.results[run_id]
            result = pickle.loads(envelope.value) if envelope.value is not None else None
            if result is None:
                continue
            items = result if isinstance(result, (list, tuple)) else [result]
            self.console.text("".join(f"{item}\n" for item in items))
