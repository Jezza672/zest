"""The Linux adapter: subreaper, /proc, clones and pseudo-terminals."""

import os
import subprocess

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

PR_SET_CHILD_SUBREAPER = 36
FICLONE = 0x40049409


def become_subreaper() -> bool:
    """Make orphaned descendants of this process reparent to it, so it can find and stop them (J7)."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0


def _parents() -> dict[int, int]:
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
    """Every process below `pid`, found through the parent ids in /proc."""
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
    """Stop `pid` and everything below it. See `_posix.stop_tree` for `proc`."""
    _stop_tree(pid, descendants, grace, proc)


def boot_id() -> str:
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def pid_namespace() -> str:
    return os.readlink("/proc/self/ns/pid")


def process_start_time(pid: int) -> int:
    """The process's start time in clock ticks since boot, field 22 of /proc/<pid>/stat."""
    with open(f"/proc/{pid}/stat", "rb") as f:
        data = f.read().decode(errors="replace")
    return int(data.rpartition(")")[2].split()[19])


def clone_file(src: str, dst: str) -> None:
    """Copy-on-write clone with FICLONE, or a plain copy when the filesystem can't clone: overlayfs and tmpfs
    refuse the ioctl, and so does a clone between two filesystems.

    Raises:
        FileExistsError: `dst` exists.
    """
    import fcntl
    import shutil

    with open(src, "rb") as s, open(dst, "xb") as d:
        try:
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
        except OSError:
            shutil.copyfileobj(s, d)


def open_pty() -> tuple[int, int]:
    import pty

    return pty.openpty()


def exclude_from_backup(path: str) -> None:
    """Nothing to do: backup tools on Linux read CACHEDIR.TAG."""
