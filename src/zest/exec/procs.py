"""Process groups, subreaping and stopping a run's process tree (J7)."""

import os
import subprocess
from collections.abc import Sequence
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
