"""The project's `.zest/` as one invocation uses it: the file index, the invocation's records and the local executor.

Closing the workspace cleans up all three (wiki Architecture §1, *Lifecycle of an invocation*).

Reading the cache needs only the layout and the file index. The executor is made on first use: making it
creates `.zest/`, registers the invocation as live and starts the first worker. Whatever was made is cleaned up,
in reverse order, when the workspace is closed.
"""

import os
import shutil
from contextlib import ExitStack
from functools import cached_property
from types import TracebackType
from typing import Self

from zest.core.resources import CPUS, Capacity
from zest.exec import procs
from zest.exec.executors.local import LocalExecutor
from zest.frontend.settings import Settings
from zest.session.ports import CommandLine
from zest.state import layout, live, usage
from zest.state.fileindex import FileIndex


def local_capacity(args: CommandLine, root: str) -> Capacity:
    """Work out what the local machine can give: its CPUs and the `local-resources` setting.

    Args:
        args: The parsed command line, whose `-j` sets the CPUs.
        root: The project root, where the settings files are.

    Returns:
        The capacity of the local executor.

    Raises:
        UsageError: A setting has the wrong form.
    """
    jobs = args.value("jobs")
    settings = Settings(root, {} if jobs is None else {"cpus": jobs}, os.environ)
    return Capacity({**settings.local_resources(), CPUS: settings.cpus()})


class Workspace:
    """The `.zest/` of a project, the file index and the executor of one invocation.

    Use it as a context manager. Leaving it writes the usage record and the file index (when the executor was
    made), closes the executor, removes the invocation's run directory and drops its live record.
    """

    def __init__(self, root: str, capacity: Capacity) -> None:
        """Describe the `.zest/` of a project without creating anything.

        Args:
            root: The project root.
            capacity: What the local executor can give, which it is made with.
        """
        self.root = root
        self.capacity = capacity
        self.layout = layout.Layout(root)
        self.index = FileIndex(self.layout)
        self.id = layout.new_invocation_id()
        self.used: list[tuple[str, float]] = []
        """The entries this invocation restored or found up to date, and the seconds each saved."""
        self.stored: list[tuple[str, int]] = []
        """The entries this invocation stored, and their sizes."""
        self._stack = ExitStack()

    def __enter__(self) -> Self:
        """Return the workspace; leaving the `with` block cleans up whatever was made."""
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Clean up, telling the executor to stop busy workers when the block ends with an exception.

        Args:
            exc_type: The exception's type, or None when the block ended normally.
            exc: The exception, or None.
            traceback: Its traceback, or None.
        """
        self._stack.__exit__(exc_type, exc, traceback)

    @property
    def exists(self) -> bool:
        """Whether the project has a `.zest/` directory now."""
        return os.path.isdir(self.layout.zest)

    @cached_property
    def executor(self) -> LocalExecutor:
        """Start the local executor on first use.

        The first use creates `.zest/`, registers this invocation as live and starts the first worker, so that
        its start-up overlaps whatever the invocation does next. The executor is closed when the workspace exits.

        Returns:
            The executor.

        Raises:
            StateError: `.zest/` can't be created, or its filesystem fails the probe.
        """
        layout.ensure(self.root)
        self._stack.callback(live.unregister, live.register(self.layout, self.id))
        run_dir = self.layout.run_dir(self.id)
        os.makedirs(run_dir, exist_ok=True)
        self._stack.callback(shutil.rmtree, run_dir, ignore_errors=True)
        procs.subreap()
        executor = LocalExecutor(self.layout, self.id, self.root, self.capacity)
        self._stack.callback(procs.stop_orphans)

        def close_executor(exc_type: type[BaseException] | None, *_: object) -> None:
            """Close the executor, stopping busy workers when the block ended with an exception.

            Args:
                exc_type: The exception's type, or None when the block ended normally.
                *_: The rest of the exit arguments, which aren't used.
            """
            # A worker still busy when the block ends with an exception means we're leaving early, for example
            # after Ctrl-C.
            executor.close(stop=exc_type is not None)

        self._stack.push(close_executor)
        executor.prestart()
        self._stack.callback(self._write_state)
        return executor

    def _write_state(self) -> None:
        """Write the usage record and the file index, which are the invocation's last writes to `.zest/`."""
        try:
            self.index.save()
            usage.write(self.layout, self.id, [usage.Used(e, t) for e, t in self.used], self.stored)
        except OSError:
            # The invocation's results are already out. The file index only saves hashing next time and the usage
            # record only feeds the tidy-up's totals, so a `.zest/` that can't be written (read-only or full
            # filesystem) loses those and nothing else.
            pass
