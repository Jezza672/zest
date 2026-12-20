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
    """Start a process that leads its own session and process group."""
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
    """
    if proc.poll() is None:
        adapter.stop_tree(proc.pid, grace, proc)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    adapter.stop_group(proc.pid, grace)


def stop_orphans(grace: float = 1.0) -> None:
    """Stop processes that were reparented to this one, such as a task's detached daemons."""
    for pid in adapter.descendants(os.getpid()):
        adapter.stop_tree(pid, grace)
