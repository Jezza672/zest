"""The macOS adapter.

Processes are stopped by process group and by the process tree `ps` reports. macOS has no subreaper, so a
task's processes that detach from the worker's group can outlive the run (J7). Files are cloned with
`clonefile` and copied where the filesystem can't clone. Reading the boot id and process start times and
opening pseudo-terminals raise `PlatformError`.
"""

import ctypes
import os
import plistlib
import shutil
import subprocess

from zest.platform import unsupported
from zest.platform._posix import (
    is_alive,
    reap,
    start_in_group,
    stop_group,
    wait_stopped,
)
from zest.platform._posix import stop_tree as _stop_tree

__all__ = [
    "become_subreaper",
    "boot_id",
    "clone_file",
    "descendants",
    "exclude_from_backup",
    "is_alive",
    "open_pty",
    "pid_namespace",
    "process_start_time",
    "reap",
    "start_in_group",
    "stop_group",
    "stop_tree",
    "wait_stopped",
]


def become_subreaper() -> bool:
    """Report that macOS can't make this process a subreaper, so orphaned descendants can't be collected."""
    return False


def descendants(pid: int) -> list[int]:
    """List every process below a process, from `ps`.

    Args:
        pid: The process id.

    Returns:
        The descendants; empty when `ps` can't run.
    """
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False).stdout
    except OSError:
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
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


def boot_id() -> str:
    """Raise `PlatformError`: macOS has no readable boot id."""
    raise unsupported("macOS", "reading the boot id")


def pid_namespace() -> str:
    """The identifier of the PID namespace, which is empty because macOS has none."""
    return ""  # macOS has no PID namespaces


def process_start_time(pid: int) -> int:
    """Raise `PlatformError`: macOS has no process start time in clock ticks.

    Args:
        pid: The process id.
    """
    raise unsupported("macOS", "reading a process start time")


def clone_file(src: str, dst: str) -> None:
    """Copy-on-write clone with `clonefile`, or a plain copy when the filesystem can't clone.

    Args:
        src: The file to copy.
        dst: The file to create.

    Raises:
        FileExistsError: `dst` exists.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0:
            return
    except OSError, AttributeError:
        pass
    with open(src, "rb") as s, open(dst, "xb") as d:
        shutil.copyfileobj(s, d)


def open_pty() -> tuple[int, int]:
    """Raise `PlatformError`: opening a pseudo-terminal isn't supported on macOS."""
    raise unsupported("macOS", "opening a pseudo-terminal")


def exclude_from_backup(path: str) -> None:
    """Exclude a folder from Time Machine by setting the attribute that `tmutil addexclusion` sets.

    Args:
        path: The folder to exclude.
    """
    try:
        value = plistlib.dumps("com.apple.backupd", fmt=plistlib.FMT_BINARY)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.setxattr(os.fsencode(path), b"com.apple.metadata:com_apple_backup_excludeItem", value, len(value), 0, 0)
    except OSError, AttributeError:
        pass
