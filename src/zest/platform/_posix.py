"""What Linux and macOS share: process groups, liveness, stopping a process tree and pseudo-terminals."""

import fcntl
import os
import pty
import signal
import struct
import subprocess
import termios
import time
from collections.abc import Callable, Iterable


def start_in_group() -> dict:
    """Make the keyword arguments for `subprocess.Popen` that make the child lead its own session and group."""
    return {"start_new_session": True}


def reap(pid: int) -> None:
    """Collect `pid` if it is a child of ours that has exited, so it doesn't stay a zombie.

    Not for the pid of a `subprocess.Popen`: collecting it here would take its exit status away from the
    Popen object.

    Args:
        pid: The process id. A negative number names a process group.
    """
    try:
        os.waitpid(pid, os.WNOHANG)
    except OSError:
        pass


def is_alive(pid: int) -> bool:
    """Say whether a process is running.

    An exited child of ours is collected first, as `reap` does.

    Args:
        pid: The process id.

    Returns:
        True when the process exists, including one that this user may not signal.
    """
    reap(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_exists(pid: int) -> bool:
    """Say whether a process exists, without collecting it when it is an exited child of ours.

    Another process's liveness is asked this way, because collecting a child would take its exit status away
    from whoever started it.

    Args:
        pid: The process id.

    Returns:
        True when the process exists, including one that is stopped, one that this user may not signal and a
        child that has exited but hasn't been collected.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_stopped(pids: Iterable[int], timeout: float) -> list[int]:
    """Wait until none of some processes is alive, or the time runs out.

    Args:
        pids: The process ids.
        timeout: The longest time to wait, in seconds.

    Returns:
        The ids of the processes still alive.
    """
    deadline = time.monotonic() + timeout
    alive = [p for p in pids if is_alive(p)]
    while alive and time.monotonic() < deadline:
        time.sleep(0.01)
        alive = [p for p in alive if is_alive(p)]
    return alive


def _signal(pid: int, sig: int, group: bool) -> None:
    """Send a signal to a process or a process group, ignoring one that is gone or isn't ours.

    Args:
        pid: The process id, or the process group id when `group` is set.
        sig: The signal number.
        group: Send the signal to the process group.
    """
    try:
        if group:
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except ProcessLookupError, PermissionError:
        pass


def stop_tree(
    pid: int, descendants: Callable[[int], Iterable[int]], grace: float = 3.0, proc: subprocess.Popen | None = None
) -> None:
    """Stop a process, the process group it leads and its descendants.

    Sends SIGTERM, waits, then SIGKILL. When `proc` is the Popen object of `pid`, it is the one that collects
    the process, and nothing is sent to `pid` or its group once it has been collected, because the number may
    belong to another process by then.

    Args:
        pid: The process to stop.
        descendants: Finds the processes below a process id.
        grace: Seconds to wait after SIGTERM before SIGKILL.
        proc: The Popen object of `pid`, when the caller has one.
    """
    root_gone = False

    def root_alive() -> bool:
        """Say whether `pid` is still running, remembering once it isn't."""
        nonlocal root_gone
        if not root_gone:
            root_gone = proc.poll() is not None if proc is not None else not is_alive(pid)
        return not root_gone

    others = descendants(pid)
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        if root_alive():
            _signal(pid, sig, group=True)
            _signal(pid, sig, group=False)
            if sig == signal.SIGTERM:
                _signal(pid, signal.SIGCONT, group=True)
        for victim in others:
            _signal(victim, sig, group=False)
        deadline = time.monotonic() + wait
        while True:
            others = [p for p in others if is_alive(p)]
            if not others and not root_alive():
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)


def stop_group(pgid: int, grace: float = 3.0) -> None:
    """Stop every member of process group `pgid` that is still running: SIGTERM, then SIGKILL after `grace`.

    For the group of a worker that has ended. The group number stays assigned to the group while any member
    exists, so signalling it reaches only the worker's leftovers. Nothing is sent once the group has no
    members, and never to the caller's own group. Members that are children of this process are collected.

    Args:
        pgid: The process group id.
        grace: Seconds to wait after SIGTERM before SIGKILL.
    """
    if pgid <= 1 or pgid == os.getpgrp():
        return
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError, PermissionError:
            return
        deadline = time.monotonic() + wait
        while True:
            reap(-pgid)
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError, PermissionError:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)


def has_pty() -> bool:
    """Say whether this platform has pseudo-terminals.

    Returns:
        True.
    """
    return True


def open_pty() -> tuple[int, int]:
    """Open a pseudo-terminal.

    Returns:
        Its master and slave file descriptors.
    """
    return pty.openpty()


def window_size(fd: int) -> tuple[int, int]:
    """Read the size of a terminal.

    Args:
        fd: A descriptor of the terminal.

    Returns:
        The rows and columns.

    Raises:
        OSError: The descriptor isn't a terminal.
    """
    rows, columns = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))[:2]
    return rows, columns


def set_window_size(fd: int, rows: int, columns: int) -> None:
    """Set the size of a terminal.

    Args:
        fd: A descriptor of the terminal.
        rows: The number of rows.
        columns: The number of columns.

    Raises:
        OSError: The descriptor isn't a terminal.
    """
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))


def take_controlling_terminal(fd: int) -> None:
    """Make a terminal the controlling terminal of this process, so that Ctrl-C typed into it reaches the process.

    Args:
        fd: A descriptor of the terminal.

    Raises:
        OSError: The process isn't a session leader, or already has a controlling terminal.
    """
    fcntl.ioctl(fd, termios.TIOCSCTTY, 0)


def pass_typing_through(fd: int) -> list:
    """Set a terminal to hand typed characters on as they come, without echoing them.

    Ctrl-C still raises an interrupt.

    Args:
        fd: A descriptor of the terminal.

    Returns:
        The terminal's settings from before, for `restore_mode`.

    Raises:
        OSError: The descriptor isn't a terminal.
    """
    try:
        before = termios.tcgetattr(fd)
        changed = termios.tcgetattr(fd)
        changed[3] &= ~(termios.ICANON | termios.ECHO)
        changed[6][termios.VMIN], changed[6][termios.VTIME] = 1, 0
        termios.tcsetattr(fd, termios.TCSADRAIN, changed)
    except termios.error as e:
        raise OSError(str(e)) from e
    return before


def restore_mode(fd: int, mode: list) -> None:
    """Put a terminal's settings back.

    Args:
        fd: A descriptor of the terminal.
        mode: What `pass_typing_through` returned.

    Raises:
        OSError: The settings can't be restored.
    """
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, mode)
    except termios.error as e:
        raise OSError(str(e)) from e
