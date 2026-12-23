"""The project's `.zest/` as one invocation uses it: the file index, the invocation's records and the executors.

Closing the workspace cleans up all of them (wiki Architecture §1, *Lifecycle of an invocation*).

Reading the cache needs only the layout and the file index. The local executor is made on first use: making it
creates `.zest/`, registers the invocation as live and starts the first worker. The executors that Zestfiles
declare are made when they first start a run. Whatever was made is cleaned up, in reverse order, when the workspace
is closed.
"""

import os
import shutil
from collections.abc import Mapping
from contextlib import ExitStack
from functools import cached_property, partial
from types import TracebackType
from typing import Self

from zest.core.resources import Capacity
from zest.exec import procs
from zest.exec.executors.base import Executor
from zest.exec.executors.farm import FarmExecutor
from zest.exec.executors.lazy import LazyExecutor
from zest.exec.executors.local import LocalExecutor
from zest.exec.executors.python import PythonExecutor
from zest.exec.executors.template import TemplateExecutor
from zest.frontend.declarations import ExecutorDecl
from zest.session.placement import capacity_of
from zest.state import layout, live, usage
from zest.state.fileindex import FileIndex


class Workspace:
    """The `.zest/` of a project, the file index and the executors of one invocation.

    Use it as a context manager. Leaving it writes the usage record and the file index (when the executor was
    made), closes the executors, removes the invocation's run directory and drops its live record.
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
        self._farms: dict[str, LazyExecutor] = {}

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

        The first use creates `.zest/`, registers this invocation as live, starts its heartbeat and starts the first
        worker, so that its start-up overlaps whatever the invocation does next. The executor is closed when the
        workspace exits.

        Returns:
            The executor.

        Raises:
            StateError: `.zest/` can't be created, or its filesystem fails the probe.
        """
        layout.ensure(self.root)
        record = live.register(self.layout, self.id)
        self._stack.callback(live.unregister, record)
        beat = live.Heartbeat(record)
        beat.start()
        self._stack.callback(beat.stop)
        run_dir = self.layout.run_dir(self.id)
        os.makedirs(run_dir, exist_ok=True)
        self._stack.callback(self._remove_run_dir, run_dir)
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

    def farms(self, declared: Mapping[str, ExecutorDecl]) -> list[Executor]:
        """Give the declared executors other than `local`, each made when it first starts a run.

        Each is closed when the workspace exits, if it was made. The local executor is started first, because
        the farm executors keep their specs in the run directory that starting it creates. That directory is removed
        when the workspace exits, except when a farm job was cancelled or may still be running.

        Args:
            declared: The executors the Zestfiles declare, by name.

        Returns:
            One executor for each declared one, in order of declaration. The same objects come back on every call.
        """
        local = self.executor
        for name, decl in declared.items():
            if name not in self._farms:
                lazy = LazyExecutor(name, capacity_of(decl), partial(self._make_farm, decl, local))
                self._stack.callback(lazy.close)
                self._farms[name] = lazy
        return list(self._farms.values())

    def _make_farm(self, decl: ExecutorDecl, local: LocalExecutor) -> FarmExecutor:
        """Make the executor a declaration describes.

        Args:
            decl: The declared executor.
            local: The local executor, which gives the interpreter that runs jobs.

        Returns:
            A template executor when the declaration has a submit template, otherwise a Python executor.
        """
        capacity = capacity_of(decl)
        if decl.submit is not None:
            return TemplateExecutor(
                decl.name, decl.submit, decl.interactive, capacity, self.layout, self.id, self.root, local.python
            )
        return PythonExecutor(decl.name, decl.farm, capacity, self.layout, self.id, self.root, local.python)

    def _remove_run_dir(self, run_dir: str) -> None:
        """Remove the invocation's run directory unless a farm job or an interactive job may still be running.

        The directory holds the cancel marker, the specs of queued jobs and the logs that running jobs write into
        (J40).

        Args:
            run_dir: The invocation's run directory.
        """
        if self.executor.settled and all(farm.settled for farm in self._farms.values()):
            shutil.rmtree(run_dir, ignore_errors=True)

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
