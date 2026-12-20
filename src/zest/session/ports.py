"""What the session is given to work with: the parsed command line and the terminal.

The session reads the command line through `CommandLine` and tells the user things through `Terminal`. The
values a terminal receives carry facts (task names, values, the failure, the arguments of a rerun), and the
terminal words them: failure chains, rerun commands and the list of requested tasks that didn't run are worded
in `surfaces/reports`.

The session words three kinds of text itself: the messages of the errors it raises (usage and check errors,
including a blocked restore), the warnings it passes to `Terminal.warning` (a hash clash, an f-string passed to
`sh`), and the reasons of the `--plan` rows, which the tests and `--plan` read as data (wiki Architecture §1,
*Inside the session*).
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING, NamedTuple, Protocol

from zest.core.encoding import Encoded
from zest.core.ir import TaskSpec

if TYPE_CHECKING:
    # Annotation-only imports of modules kept off the fast path (J45).
    from zest.exec.protocol import ErrorInfo
    from zest.state.logs import LogRecord

# Flags that the command answers without running tasks. A command that names tasks and has none of them runs them.
_STOPS_AT_LOADING = ("help", "list", "version", "where", "plan", "why", "log", "what")


class CommandLine(Protocol):
    """The parsed command line an invocation reads.

    It has the tasks and `key=value` pairs it names, what follows `--`, and its flags.
    """

    tasks: list[tuple[str | None, str]]
    values: list[tuple[str, str]]
    passthrough: list[str]

    def flag(self, key: str) -> bool:
        """Whether a flag was given.

        Args:
            key: The flag's key in the flag table.

        Returns:
            True when the flag is given. A flag given an empty value counts as not given.
        """
        ...

    def value(self, key: str) -> str | None:
        """The text a flag was given.

        Args:
            key: The flag's key in the flag table.

        Returns:
            The text of a flag that takes a value, or of `--rerun` given names. None when the flag isn't
            given, or is given without a value.
        """
        ...


class Rerun(NamedTuple):
    """What the command that runs a task again is made of."""

    task: str
    """The task as it is named on the command line."""
    given: tuple[str, ...]
    """The `key=value` pairs the task needs."""
    directory: str
    """The `-C` directory, empty when the command line has none."""
    passthrough: tuple[str, ...]
    """The arguments after `--`, empty when the task takes none."""


class FailedRun(NamedTuple):
    """A run that failed, and what the user is told about it."""

    task: str
    """The name of the failed run's task."""
    own: tuple[tuple[str, Encoded], ...]
    """The values the failed run received."""
    error: ErrorInfo
    """What the failure reported."""
    chain: tuple[str, ...]
    """The names of the tasks from the first requested run that needs the failed run, down to the task the
    failed run depends on, not including the failed run."""
    others: tuple[tuple[str, ...], ...]
    """The same chain for each other requested run that couldn't run because of the failure."""
    rerun: Rerun
    """The command that runs the failed run again."""


class Terminal(Protocol):
    """What an invocation tells the user: warnings, run output, restored runs, failures and plain text."""

    def warning(self, text: str) -> None:
        """Show a warning.

        Args:
            text: The warning.
        """
        ...

    def run_started(
        self, run_id: str, task: str, own: Sequence[tuple[str, Encoded]], named: bool, terminal: bool = False
    ) -> None:
        """Take in a run that begins to execute.

        Its output is shown as it happens when `named`, and held back until the run ends otherwise.

        Args:
            run_id: The run's id, which names it in the calls that follow.
            task: The task's name.
            own: The values the run receives.
            named: Whether the command line named the run's task.
            terminal: Whether the run is interactive and has the terminal. Its output is on the terminal already,
                and everything else is held back until it ends.
        """
        ...

    def record(self, run_id: str, record: LogRecord) -> None:
        """Show one log record of a run.

        Args:
            run_id: The run that wrote the record.
            record: The record.
        """
        ...

    def run_ended(self, run_id: str, failed: bool) -> None:
        """Take in a run that ended, which is shown the output that was held back when it failed.

        Args:
            run_id: The run, as `run_started` was given it. A run that never started, such as one restored from
                the cache, is ignored.
            failed: Whether the run failed.
        """
        ...

    def run_failed(self, failure: FailedRun) -> None:
        """Show a failed run.

        The report has the requested tasks that couldn't run because of it, and the command that runs it again.

        Args:
            failure: The failed run and what it blocked.
        """
        ...

    def run_restored(self, task: str, own: Sequence[tuple[str, Encoded]], started: float, saved: float) -> None:
        """Show a run that was restored or was already up to date, with when it ran and the time it saved.

        Args:
            task: The task's name.
            own: The values the run receives.
            started: When the original run started, as seconds since the epoch.
            saved: The seconds the restore saved.
        """
        ...

    def not_run(self, chain: str) -> None:
        """Show a requested task that couldn't run because something it needs failed.

        Args:
            chain: The task, the tasks below it and the failed run, worded as a chain.
        """
        ...

    def text(self, text: str) -> None:
        """Write text to the standard output.

        Args:
            text: What to write, with its line ends.
        """
        ...


def will_execute(args: CommandLine) -> bool:
    """Say whether the command will run tasks.

    Args:
        args: The parsed command line.

    Returns:
        True when it names tasks and has none of the flags that make it answer without running them.
    """
    return bool(args.tasks) and not any(args.flag(f) for f in _STOPS_AT_LOADING)


def rerun_for(args: CommandLine, spec: TaskSpec) -> bool:
    """Say whether `--rerun` applies to the runs of a task.

    Args:
        args: The parsed command line.
        spec: The task.

    Returns:
        True when `--rerun` is given without names, or lists the task by name.
    """
    names = args.value("rerun")
    if names is None:
        return args.flag("rerun")
    return spec.name in names.split(",")
