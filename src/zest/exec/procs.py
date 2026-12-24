"""Process groups, subreaping and stopping a run's process tree (J7)."""

import contextlib
import ctypes
import os
import signal
import subprocess
import threading
import time
from collections.abc import Generator, Sequence
from typing import IO

from zest.platform import adapter


def popen_in_group(
    argv: Sequence[str] | str,
    *,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    cwd: str | None = None,
    close_fds: bool = True,
) -> subprocess.Popen:
    """Start a process that leads its own session and process group.

    Args:
        argv: The program and its arguments, or a command for the shell.
        stdin: The child's standard input, as for `subprocess.Popen`.
        stdout: The child's standard output.
        stderr: The child's standard error.
        cwd: The child's working directory.
        close_fds: Close file descriptors other than the standard ones in the child.

    Returns:
        The started process.
    """
    return subprocess.Popen(
        argv, **adapter.start_in_group(), stdin=stdin, stdout=stdout, stderr=stderr, cwd=cwd, close_fds=close_fds
    )


def subreap() -> bool:
    """Become a child subreaper where the platform has one, so orphaned descendants come to this process."""
    return adapter.become_subreaper()


def stop(proc: subprocess.Popen, grace: float = 3.0) -> None:
    """Stop a child process and everything it started, and collect it.

    Processes left in the group of a child started by `popen_in_group` are stopped as well, whether the
    child is running or has exited. Call it before anything else collects the child: once the child is
    collected its group number can be reused, and the group stop could then reach unrelated processes.

    Args:
        proc: The child, started by `popen_in_group`.
        grace: How long to wait, in seconds, for each step to end the processes before killing them.
    """
    if proc.poll() is None:
        adapter.stop_tree(proc.pid, grace, proc)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    adapter.stop_group(proc.pid, grace)


def stop_started(proc: subprocess.Popen, grace: float = 3.0) -> None:
    """Stop a child process and everything it started, leaving another thread to collect the child.

    The thread that waits for the child collects it. Call `stop_leftovers` after that.

    Args:
        proc: The child, started by `popen_in_group`, which another thread is waiting for.
        grace: How long to wait, in seconds, for each step to end the processes before killing them.
    """
    adapter.stop_tree(proc.pid, grace, proc)


def stop_leftovers(proc: subprocess.Popen, grace: float = 3.0) -> None:
    """Stop the processes still in the group of a child that has been collected.

    The group number stays assigned to the group while any member exists, so this reaches only the child's leftovers.

    Args:
        proc: The child, started by `popen_in_group`, that has been collected.
        grace: How long to wait, in seconds, for each step to end the processes before killing them.
    """
    adapter.stop_group(proc.pid, grace)


def stop_orphans(grace: float = 1.0) -> None:
    """Stop processes that were reparented to this one, such as a task's detached daemons.

    Args:
        grace: How long to wait, in seconds, for a process to end before killing it.
    """
    for pid in adapter.descendants(os.getpid()):
        adapter.stop_tree(pid, grace)


def stop_left_behind(grace: float = 1.0) -> int:
    """Stop the processes a task started and left running when it returned.

    A worker runs one task at a time and a task's commands have ended when it returns, so every process below the
    worker belongs to a task that has finished. These are detached processes such as daemons, which the worker
    is a parent of because it is a subreaper (J7). Processes that have exited and wait to be collected aren't counted.

    Args:
        grace: How long to wait, in seconds, for a process to end before killing it.

    Returns:
        How many processes were running.
    """
    running = [pid for pid in adapter.descendants(os.getpid()) if adapter.process_exists(pid)]
    for pid in running:
        adapter.stop_tree(pid, grace)
    return len(running)


class Halted(BaseException):
    """Raised in a task that has to stop because its claims were taken over, or because the job was cancelled.

    Derives from `BaseException` so that a task's own `except Exception` handlers, such as retry loops, can't swallow it.
    """


_halted = threading.Event()


def halted() -> bool:
    """Say whether the work of this process has been halted, so that it may start no more commands.

    Returns:
        True from `halt` until `resume`.
    """
    return _halted.is_set()


def refuse_commands() -> None:
    """Make `sh` refuse to start commands until `resume`, without stopping the ones that run."""
    _halted.set()


def resume() -> None:
    """Allow commands again, before the next work item starts."""
    _halted.clear()


def halt(grace: float = 1.0) -> None:
    """Stop every process below this one, and refuse to start more until `resume`.

    A task whose claims were taken over must stop writing at once. Its children are signalled but not collected,
    so the code that started them sees them end by a signal; collecting them here would make a command that was
    killed look as if it had succeeded. Processes that were reparented to this one, such as a task's detached
    daemons, are stopped as well.

    Args:
        grace: How long to wait, in seconds, after SIGTERM before SIGKILL.
    """
    refuse_commands()
    victims = adapter.descendants(os.getpid())
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in victims:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)
        deadline = time.monotonic() + (grace if sig == signal.SIGTERM else 2.0)
        while victims and time.monotonic() < deadline:
            time.sleep(0.01)
            victims = [pid for pid in victims if adapter.process_exists(pid)]
        if not victims:
            return


def interrupt(thread_id: int) -> None:
    """Raise `Halted` in a thread when it next runs Python code.

    Args:
        thread_id: The thread's identifier, as `threading.get_ident` gives it.
    """
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), ctypes.py_object(Halted))


class TaskWindow:
    """Lets another thread interrupt the thread that runs a task, while the task runs and not before or after."""

    def __init__(self) -> None:
        """Prepare a window that nobody is inside."""
        # The id of the thread inside the window; 0 when none is. Plain assignments are atomic, and the task's
        # thread takes no lock, so an interrupt can't leave one locked when it lands inside `open`.
        self._thread = 0

    @contextlib.contextmanager
    def open(self) -> Generator[None]:
        """Mark the calling thread as running the task, for the length of the block.

        Yields:
            Nothing; the block is the task.
        """
        self._thread = threading.get_ident()
        try:
            yield
        finally:
            self._thread = 0

    def interrupt(self) -> None:
        """Raise `Halted` in the thread inside the window, if there is one.

        The exception arrives when that thread next runs Python code, so a task blocked in a system call stops
        after the call returns.
        """
        thread = self._thread
        if thread:
            interrupt(thread)
