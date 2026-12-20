"""The macOS adapter. Processes are stopped by process group and by the process tree `ps` reports. macOS has
no subreaper, so a task's processes that detach from the worker's group can outlive the run (J7).
Files are cloned with `clonefile` and copied where the filesystem can't clone. Reading the boot time and opening
pseudo-terminals raise PlatformError."""

import os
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
    return False


def descendants(pid: int) -> list[int]:
    """Every process below `pid`, from `ps`."""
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
    """Stop `pid` and everything below it. See `_posix.stop_tree` for `proc`."""
    _stop_tree(pid, descendants, grace, proc)


def boot_id() -> str:
    raise unsupported("macOS", "reading the boot id")


def pid_namespace() -> str:
    return ""  # macOS has no PID namespaces


def process_start_time(pid: int) -> int:
    raise unsupported("macOS", "reading a process start time")


def clone_file(src: str, dst: str) -> None:
    """Copy-on-write clone with `clonefile`, or a plain copy when the filesystem can't clone.

    Raises:
        FileExistsError: `dst` exists.
    """
    import ctypes
    import shutil

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0:
            return
    except OSError, AttributeError:
        pass
    with open(src, "rb") as s, open(dst, "xb") as d:
        shutil.copyfileobj(s, d)


def open_pty() -> tuple[int, int]:
    raise unsupported("macOS", "opening a pseudo-terminal")


def exclude_from_backup(path: str) -> None:
    """Exclude `path` from Time Machine by setting the same attribute `tmutil addexclusion` sets."""
    import ctypes
    import plistlib

    try:
        value = plistlib.dumps("com.apple.backupd", fmt=plistlib.FMT_BINARY)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.setxattr(os.fsencode(path), b"com.apple.metadata:com_apple_backup_excludeItem", value, len(value), 0, 0)
    except OSError, AttributeError:
        pass
