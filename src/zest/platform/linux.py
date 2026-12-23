"""The Linux adapter: subreaper, /proc, clones and pseudo-terminals."""

import ctypes
import fcntl
import os
import shutil
import subprocess

from zest.platform._posix import (
    has_pty,
    is_alive,
    open_pty,
    pass_typing_through,
    reap,
    restore_mode,
    set_window_size,
    start_in_group,
    stop_group,
    take_controlling_terminal,
    wait_stopped,
    window_size,
)
from zest.platform._posix import process_exists as _process_exists
from zest.platform._posix import stop_tree as _stop_tree

__all__ = [
    "become_subreaper",
    "boot_id",
    "clone_file",
    "descendants",
    "exclude_from_backup",
    "has_pty",
    "is_alive",
    "open_pty",
    "pass_typing_through",
    "pid_namespace",
    "process_exists",
    "process_start_time",
    "reap",
    "restore_mode",
    "set_window_size",
    "start_in_group",
    "stop_group",
    "stop_tree",
    "take_controlling_terminal",
    "wait_stopped",
    "window_size",
]

PR_SET_CHILD_SUBREAPER = 36
FICLONE = 0x40049409


def become_subreaper() -> bool:
    """Make orphaned descendants of this process reparent to it, so it can find and stop them (J7).

    Returns:
        Whether the kernel accepted the request.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0


def _parents() -> dict[int, int]:
    """Read the parent of every process from /proc, as a map from process id to parent id."""
    parents = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                data = f.read().decode(errors="replace")
        except OSError:
            continue
        fields = data.rpartition(")")[2].split()
        if len(fields) > 1:
            parents[int(name)] = int(fields[1])
    return parents


def descendants(pid: int) -> list[int]:
    """Find every process below a process, through the parent ids in /proc.

    Args:
        pid: The process id.

    Returns:
        The ids of the children, grandchildren and so on; empty when the process has none.
    """
    parents = _parents()
    children: dict[int, list[int]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    found, queue = [], [pid]
    while queue:
        for child in children.get(queue.pop(), ()):
            found.append(child)
            queue.append(child)
    return found


def stop_tree(pid: int, grace: float = 3.0, proc: subprocess.Popen | None = None) -> None:
    """Stop a process and everything below it.

    Args:
        pid: The process to stop.
        grace: Seconds to wait after SIGTERM before SIGKILL.
        proc: The Popen object of `pid`, when the caller has one (see `_posix.stop_tree`).
    """
    _stop_tree(pid, descendants, grace, proc)


def process_exists(pid: int) -> bool:
    """Say whether a process is running, without collecting it when it is an exited child of ours.

    A process that has exited and waits to be collected (a zombie) isn't running, so it doesn't count.

    Args:
        pid: The process id.

    Returns:
        True when the process exists and isn't a zombie; a stopped process counts.
    """
    if not _process_exists(pid):
        return False
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode(errors="replace")
    except OSError:
        return False
    return data.rpartition(")")[2].split()[0] != "Z"


def boot_id() -> str:
    """Identify this boot of the machine, which changes when it restarts."""
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def pid_namespace() -> str:
    """Identify the PID namespace of this process."""
    return os.readlink("/proc/self/ns/pid")


def process_start_time(pid: int) -> int:
    """Read when a process started, which tells a process from a later one that reuses its id.

    Args:
        pid: The process id.

    Returns:
        The start time in clock ticks since boot, from field 22 of /proc/<pid>/stat.

    Raises:
        OSError: The process doesn't exist.
    """
    with open(f"/proc/{pid}/stat", "rb") as f:
        data = f.read().decode(errors="replace")
    return int(data.rpartition(")")[2].split()[19])


def clone_file(src: str, dst: str) -> None:
    """Copy a file with a copy-on-write clone (FICLONE), or a plain copy when the filesystem can't clone.

    Overlayfs and tmpfs refuse the ioctl, and so does a clone between two filesystems.

    Args:
        src: The file to copy.
        dst: The file to create.

    Raises:
        FileExistsError: `dst` exists.
    """
    with open(src, "rb") as s, open(dst, "xb") as d:
        try:
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
        except OSError:
            shutil.copyfileobj(s, d)


def exclude_from_backup(path: str) -> None:
    """Do nothing: backup tools on Linux read CACHEDIR.TAG.

    Args:
        path: The folder to exclude.
    """
