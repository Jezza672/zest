"""Receives what the scheduler reports about runs: log records, finished runs and failures.

See wiki Architecture §1, *Inside the session*.

`RunEvents` passes what it learns to the terminal as facts: the console words them (wiki Architecture §7,
*Output and cancellation*). A finished run also updates the file index, the usage record and the planner's memo
of file contents.
"""

from collections.abc import Generator, Mapping
from contextlib import contextmanager

from zest.core import ir
from zest.core.errors import UsageError
from zest.core.graph import Graph
from zest.core.ir import RunId
from zest.exec import capture, protocol
from zest.exec.protocol import ErrorInfo, ResultEnvelope
from zest.frontend import values
from zest.session.graphing import Outcome
from zest.session.loading import Zestfiles
from zest.session.planning import Planner
from zest.session.ports import CommandLine, FailedRun, Rerun, Terminal
from zest.session.workspace import Workspace
from zest.state import logs, usage
from zest.state.claims import Holder
from zest.state.logs import LogRecord


class RunEvents:
    """Shows log records and failures, and takes in what finished runs learned.

    It gives the scheduler the event interface (wiki Architecture §7, *Scheduler*).
    """

    def __init__(
        self,
        zestfiles: Zestfiles,
        graph: Graph,
        args: CommandLine,
        console: Terminal,
        workspace: Workspace,
        planner: Planner,
        outcome: Outcome,
        typed: Mapping[str, str],
    ) -> None:
        """Prepare to report on the runs of a graph.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph; runs that fan-outs add later are reported too.
            args: The parsed command line, which the rerun command repeats.
            console: Where output, restored runs and failures go.
            workspace: The project's `.zest/`, which takes the file index records and the usage record.
            planner: Forgets what a finished run wrote.
            outcome: Set to failed when a run fails.
            typed: The requested tasks as typed, by task key.
        """
        self.zestfiles = zestfiles
        self.graph = graph
        self.args = args
        self.console = console
        self.workspace = workspace
        self.planner = planner
        self.outcome = outcome
        self.typed = typed
        self.check_failures: list[str] = []
        """The access check's messages for sources that finished while `collecting_check_failures` was active."""
        self._collecting = False
        self._local_warned: set[str] = set()  # the unmatched `local=` warnings shown, by text
        self._assumed: dict[RunId, bytes | None] = {}  # runs whose cached result a fan-out was expanded from

    @contextmanager
    def collecting_check_failures(self) -> Generator[None]:
        """Keep the access check's failures of sources in `check_failures` instead of reporting them.

        This is for sources that are evaluated before any task runs and whose failure is raised as a check error.

        Yields:
            Nothing. The failures that arise inside the `with` block are collected.
        """
        self._collecting = True
        try:
            yield
        finally:
            self._collecting = False

    def assume(self, results: Mapping[RunId, ResultEnvelope]) -> None:
        """Remember the results a fan-out was expanded from.

        A run that later ends with another result is noticed.

        Args:
            results: The envelope of each run the fan-out was expanded from.
        """
        self._assumed.update({run_id: env.result_digest for run_id, env in results.items()})

    def started(self, run_id: RunId, terminal: bool) -> None:
        """Tell the terminal that a run begins to execute.

        Args:
            run_id: The run.
            terminal: Whether the run's process has the invoker's terminal. The console holds back its other
                output only when this process has a terminal to give it.
        """
        run = self.graph.runs[run_id]
        self.console.run_started(
            run_id,
            self.zestfiles.specs[run.task].name,
            run.own,
            run_id in self.graph.requested,
            terminal=terminal and capture.has_terminal(),
        )

    def waiting(self, run_id: RunId, holder: Holder) -> None:
        """Tell the terminal that a run waits for another invocation, whose output is shown as the run's own.

        Names the `Unkeyed` values the holder was given that differ from this run's, because the output shown
        was made with them. Nothing is said when the holder runs a different task, or a run whose result this one
        won't use (it isn't cached, is `@always` or interactive, or is named by `--rerun`).

        Args:
            run_id: The run.
            holder: The invocation, run and values that hold the claim the run needs.
        """
        run = self.graph.runs[run_id]
        name = self.zestfiles.specs[run.task].name
        self.console.run_started(run_id, name, run.own, run_id in self.graph.requested)
        if holder.task != run.task or not holder.shared:
            return  # the holder's result isn't what this run will use
        ours = {param: enc.text for param, enc in run.assignment}
        differing = [f"{param}={text}" for param, text, keyed in holder.values if not keyed and ours.get(param) != text]
        if differing:
            self.console.warning(
                f"`{name}` is being run by another invocation with other values for {', '.join(differing)}. "
                "They don't change what it makes, so the result is used here, and the output shown comes from that run"
            )

    def record(self, run_id: RunId, record: LogRecord) -> None:
        """Show a log record.

        A task's warning about `local=` patterns that match nothing is shown once, however many runs of the task
        give it.

        Args:
            run_id: The run that wrote the record.
            record: The record.
        """
        if record.kind == logs.LogKind.WARNING:
            text = record.data.decode(errors="replace")
            if protocol.UNMATCHED_LOCAL in text:
                if text in self._local_warned:
                    return
                self._local_warned.add(text)
        self.console.record(run_id, record)

    def finished(self, run_id: RunId, envelope: ResultEnvelope) -> None:
        """Take in a run that finished, by running or by being restored.

        Takes what the run learned about files, counts what it stored and replaced, and drops the memo of content that its
        writes may have changed.

        Args:
            run_id: The run.
            envelope: Its result.

        Raises:
            UsageError: The run ended with another result than the one a fan-out was planned from.
        """
        self.console.run_ended(run_id, envelope.status != protocol.Status.OK)
        if envelope.outputs:
            self.workspace.index.merge(envelope.outputs)
        if envelope.restored and envelope.status == protocol.Status.OK and envelope.entry:
            made = self.graph.runs[run_id]
            self.workspace.used.append(usage.Used(envelope.entry, envelope.duration))
            self._note_task(made.task)
            self.console.run_restored(
                self.zestfiles.specs[made.task].name, made.own, envelope.started, envelope.duration
            )
        if envelope.stored and envelope.entry:
            self.workspace.stored.append(usage.Added(envelope.entry, envelope.size, envelope.duration))
            if envelope.replaced:
                self.workspace.removed.append(usage.Sized(envelope.entry, envelope.replaced))
            self._note_task(self.graph.runs[run_id].task)
        if envelope.snapshot is not None:
            name, size = envelope.snapshot
            self.workspace.stored.append(usage.Added(name, size, 0.0, ran=False))
            self._note_task(self.graph.runs[run_id].task)
        if not envelope.restored:
            self.workspace.ran.append(run_id)
        self.planner.forget(run_id)
        assumed = self._assumed.pop(run_id, None)
        if assumed is not None and envelope.status == protocol.Status.OK and envelope.result_digest != assumed:
            name = self.zestfiles.specs[self.graph.runs[run_id].task].name
            raise UsageError(
                f"the result of `{name}` is not the one its fan-out was planned from, because its inputs changed "
                "while zest was working\nrun zest again"
            )

    def _note_task(self, table_key: str) -> None:
        """Remember a task's full path, which the usage record carries so that `--cache` can name the task.

        Args:
            table_key: The task's key in the invocation's table of specs.
        """
        spec = self.zestfiles.specs[table_key]
        self.workspace.tasks[spec.id] = spec.full_path

    def failed(self, run_id: RunId, error: ErrorInfo) -> None:
        """Report a failed run.

        The report has the chain from the first requested task that needs it, the rerun command, and the other
        requested tasks that couldn't run.

        Args:
            run_id: The run.
            error: What the failure reported.
        """
        failure = self.failure_of(run_id, error)
        if failure is not None:
            self.console.run_failed(failure)

    def failure_of(self, run_id: RunId, error: ErrorInfo) -> FailedRun | None:
        """Take in a failed run and describe what the user is told about it.

        That is the chain from the first requested task that needs it and the rerun command. Sets
        `outcome.failed`.

        Args:
            run_id: The run.
            error: What the failure reported.

        Returns:
            What the user is told about the failure; None when it is an access-check failure of a source that
            `collecting_check_failures` keeps in `check_failures` instead.
        """
        if self._collecting and error.type == "CheckFailed":
            self.check_failures.append(error.message)
            return None
        self.outcome.failed = True
        first, *rest = self.graph.chains(run_id)
        failed_run = self.graph.runs[run_id]
        return FailedRun(
            task=self.zestfiles.specs[failed_run.task].name,
            own=failed_run.own,
            error=error,
            chain=self._names(first),
            others=tuple(self._names(chain) for chain in rest),
            rerun=self._again(run_id),
        )

    def _names(self, chain: list[RunId]) -> tuple[str, ...]:
        """Name the tasks of a chain, leaving out its last run, which is the failed one.

        Args:
            chain: Run ids from a requested run down to the failed run.

        Returns:
            The task names, from the requested run down.
        """
        return tuple(self.zestfiles.specs[self.graph.runs[r].task].name for r in chain[:-1])

    def _rerun(self, typed: str, given: tuple[str, ...], passthrough: bool = False) -> Rerun:
        """Make the facts of a command that runs a task again.

        Args:
            typed: The task as it is named on the command line.
            given: The `key=value` pairs the task needs.
            passthrough: Whether the arguments after `--` go with it.

        Returns:
            The command's parts.
        """
        return Rerun(
            typed,
            given,
            self.args.value("directory") or "",
            tuple(self.args.passthrough) if passthrough else (),
        )

    def _from_command_line(self, run_id: RunId, linked: set[str]) -> dict[str, str]:
        """Find the parameters of a run that take their value from the command line.

        Args:
            run_id: The run.
            linked: The parameters whose value a link fixes, which the command line doesn't give.

        Returns:
            The text each of those parameters was given on the command line, by parameter name.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        found = {}
        for name, _ in run.own:
            slot = next((s for s in spec.params if s.name == name), None)
            if slot is None or not slot.settable or name in linked:
                continue
            text = self.graph.given.get((run.task, name))
            if text is not None:
                found[name] = text
        return found

    def _again(self, run_id: RunId) -> Rerun:
        """Build the command that reruns a failed run.

        It is the task as typed for a requested run, else the task itself with its values. When a value fixed by
        a link can't be written on the command line, it is the command for the task that links it.

        Args:
            run_id: The failed run.

        Returns:
            The parts of the command.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        if run_id in self.graph.requested:
            return self._rerun_requested(run_id)
        consumers = self.graph.consumers()
        if not spec.named:
            return self._again(consumers[run_id][0])  # a source or task that can't be run by name
        linked = self.graph.linked(run_id, self.zestfiles.specs)
        if linked:
            slots = self.zestfiles.callbacks.slots[run.task]
            directory = self.zestfiles.files[spec.locator.zestfile].directory
            for name, enc in run.own:
                slot = slots.get(name)
                if (
                    name in linked
                    and slot is not None
                    and slot.role in (ir.Role.VALUE, ir.Role.INTERACTIVE)
                    and not values.reads_back_text(slot, enc, directory, spec.name, self.zestfiles.project.cwd)
                ):
                    return self._again(consumers[run_id][0])
        taken = self._from_command_line(run_id, linked)
        given = tuple(f"{name}={taken.get(name, enc.text)}" for name, enc in run.own if name in taken or name in linked)
        return self._rerun(self.zestfiles.typed_name(spec), given)

    def _rerun_requested(self, run_id: RunId) -> Rerun:
        """Build the command that runs a requested task again.

        It has the task as it was typed, and the `key=value` pairs and `--` arguments that some run it needs
        takes.

        Args:
            run_id: The requested run.

        Returns:
            The parts of the command.
        """
        specs = self.zestfiles.specs
        owners = [
            (specs[self.graph.runs[r].task], self._from_command_line(r, self.graph.linked(r, specs)))
            for r in self.graph.closure(run_id)
        ]

        def taken(key: str, text: str) -> bool:
            """Say whether a command-line value reaches a parameter of one of the runs' tasks.

            Args:
                key: The name on the command line, possibly prefixed by a task name.
                text: The value.

            Returns:
                True when a task of one of the runs has a parameter by that name with that text, and the prefix, if any,
                names the task.
            """
            owner, dot, name = key.rpartition(".")
            return any(found.get(name) == text and (not dot or spec.name == owner) for spec, found in owners)

        given = tuple(f"{key}={text}" for key, text in self.graph.raw.items() if taken(key, text))
        passthrough = any(s.role == ir.Role.ARGS for spec, _ in owners for s in spec.params)
        run = self.graph.runs[run_id]
        typed = self.typed.get(run.task) or self.zestfiles.typed_name(specs[run.task])
        return self._rerun(typed, given, passthrough)
