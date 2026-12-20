"""What the template and Python executors share: running work items as `zest._job` jobs (J4, J40).

An executor writes a spec file in the invocation's run directory for each item, has something start
`<python> -m zest._job <spec>`, learns from a thread that waits for the job when it has ended, and reads the result
file that the job wrote next to the spec. The files are on a filesystem that the invoker and the job's machine
share.
"""

import itertools
import os
import queue
import sys
from collections.abc import Mapping
from typing import NamedTuple

from zest.core.resources import Capacity
from zest.exec import protocol
from zest.exec.executors.base import End, Handle, Process
from zest.exec.protocol import WorkItem
from zest.state import atomic
from zest.state.layout import Layout

_job_numbers = itertools.count(1)
"""Numbers the jobs of every executor of the process, so that their files in one run directory have different names."""


class FarmJob(NamedTuple):
    """The files and the command of one farm job."""

    spec: str
    """The absolute path of the spec file."""
    result: str
    """The absolute path where the job writes its result."""
    output: str
    """The absolute path of the file that takes the output of the command that starts the job."""
    command: tuple[str, ...]
    """The command that runs the job: the interpreter, `-m zest._job` and the spec."""


class FarmHandle(Handle):
    """A job that an executor started."""

    __slots__ = ("job",)

    def __init__(self, id: int, item: WorkItem, job: FarmJob) -> None:
        """Create the handle of a started job.

        Args:
            id: The number that identifies the handle among the executor's handles.
            item: The work item the job runs.
            job: The job's files and command.
        """
        super().__init__(id, item)
        self.job = job


class _Ended(NamedTuple):
    """A job that a waiting thread saw end."""

    handle: FarmHandle
    status: int | None
    """The exit status of what started the job; None when it didn't start."""
    detail: str
    """What to tell the user when the job has no result."""


class FarmExecutor:
    """Runs work items as farm jobs, one item per job.

    A subclass starts a job in `_launch` and calls `_ended` from a thread that waits for it. The scheduler calls
    `start`, `poll`, `cancel` and `close` from one thread.
    """

    def __init__(
        self, name: str, capacity: Capacity, layout: Layout, invocation: str, root: str, python: str | None = None
    ) -> None:
        """Prepare the executor without starting a job.

        Args:
            name: The executor's name, as shown to the user.
            capacity: What the executor can give.
            layout: The `.zest/` layout, which gives the run directory for specs and results.
            invocation: The id of the invocation, which names the run directory.
            root: The project root.
            python: The interpreter that runs jobs. The one running Zest when omitted.
        """
        self.name = name
        self.capacity = capacity
        self.root = root
        self.python = python or sys.executable
        self._run_dir = layout.run_dir(invocation)
        self._running: dict[int, FarmHandle] = {}
        self._live: set[int] = set()
        """The ids of the jobs whose end hasn't been reported to `_ended`, cancelled or not."""
        self._cancelled = False
        self._ends: queue.Queue[_Ended] = queue.Queue()
        self._next = 0

    def start(self, item: WorkItem, amounts: Mapping[str, int]) -> Handle:
        """Write a job's spec and start the job.

        Args:
            item: The work item to run.
            amounts: The amount of each resource the item uses.

        Returns:
            The handle that `poll` reports the job's end under.
        """
        self._next += 1
        spec = os.path.join(self._run_dir, f"job-{next(_job_numbers)}{protocol.SPEC_SUFFIX}")
        job = FarmJob(
            spec,
            protocol.result_path(spec),
            os.path.splitext(spec)[0] + ".out",
            (self.python, "-m", "zest._job", spec),
        )
        handle = FarmHandle(self._next, item, job)
        self._running[handle.id] = handle
        self._live.add(handle.id)
        try:
            protocol.write_spec(spec, self.root, [item])
        except OSError as e:
            self._ended(handle, None, f"couldn't write the job's spec {spec}: {e.strerror or e}")
        else:
            self._launch(handle, amounts)
        return handle

    def poll(self, timeout: float) -> list[End]:
        """Wait up to `timeout` seconds and find the jobs that ended.

        Args:
            timeout: The longest time to wait, in seconds.

        Returns:
            One `End` for each job that ended since the last call and wasn't cancelled. It has the job's result
            when the job wrote one.
        """
        ended: list[_Ended] = []
        try:
            ended.append(self._ends.get(timeout=timeout))
            while True:
                ended.append(self._ends.get_nowait())
        except queue.Empty:
            pass
        ends = []
        for one in ended:
            if self._running.pop(one.handle.id, None) is None:
                continue  # the job was cancelled, so nothing waits for what it left
            envelopes = protocol.read_result(one.handle.job.result)
            if envelopes:
                ends.append(End(one.handle, envelopes[0]))
            else:
                ends.append(End(one.handle, None, one.status, one.detail, Process.JOB))
        return ends

    def cancel(self, handle: Handle) -> None:
        """Stop a job that hasn't ended, through the executor and through the invocation's cancel marker.

        The marker belongs to the whole invocation, so every job of it stops itself when it sees the marker, which
        covers a submit command that doesn't cancel its job when it is terminated (J40). The scheduler cancels a
        job only when it is giving up the invocation, so the other jobs are meant to stop too.

        Args:
            handle: The handle `start` returned for the job.
        """
        found = self._running.pop(handle.id, None)
        if found is None:
            return
        self._cancelled = True
        # The marker is the second way to stop the job, so a marker that can't be written leaves the first.
        try:
            atomic.create_exclusive(os.path.join(self._run_dir, protocol.CANCEL_MARKER), b"")
        except OSError:
            pass
        self._stop(found)

    @property
    def settled(self) -> bool:
        """Whether every job was seen to end and none was cancelled.

        The run directory holds the cancel marker, the specs of queued jobs and the logs of running jobs, so it
        stays until this is true (J40). A cancelled job counts as unsettled, because the executor sees only its
        submit command or `wait` end, and the job may run on until it sees the marker.
        """
        return not self._live and not self._cancelled

    def close(self) -> None:
        """Release what the executor holds when the invocation ends. The base class holds nothing."""

    def _launch(self, handle: FarmHandle, amounts: Mapping[str, int]) -> None:
        """Start the job and a thread that calls `_ended` when it has ended.

        Args:
            handle: The job to start.
            amounts: The amount of each resource the job's item uses.

        Raises:
            NotImplementedError: A subclass has to define it.
        """
        raise NotImplementedError

    def _stop(self, handle: FarmHandle) -> None:
        """Ask the executor's way of running jobs to stop one.

        Args:
            handle: The job to stop.

        Raises:
            NotImplementedError: A subclass has to define it.
        """
        raise NotImplementedError

    def _ended(self, handle: FarmHandle, status: int | None, detail: str = "") -> None:
        """Report that a job ended. It may be called from any thread.

        Args:
            handle: The job.
            status: The exit status of what started the job; None when it didn't start.
            detail: What to tell the user when the job has no result.
        """
        self._live.discard(handle.id)
        self._ends.put(_Ended(handle, status, detail))
