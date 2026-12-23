"""The Windows adapter: every operation raises PlatformError, except that `has_pty` says there are no pseudo-terminals."""

from collections.abc import Callable
from typing import Never

from zest.platform import unsupported


def _stub(operation: str) -> Callable[..., Never]:
    """Make a function that stands in for an operation Windows doesn't support.

    Args:
        operation: What the operation does, as a phrase such as "cloning a file".

    Returns:
        A function that accepts any arguments and raises `PlatformError`.
    """

    def fail(*args: object, **kwargs: object) -> Never:
        """Raise `PlatformError` for the operation.

        Args:
            *args: Ignored.
            **kwargs: Ignored.
        """
        raise unsupported("Windows", operation)

    fail.__name__ = operation.replace(" ", "_")
    return fail


become_subreaper = _stub("becoming a subreaper")
descendants = _stub("listing child processes")
is_alive = _stub("checking whether a process is alive")
process_exists = _stub("checking whether a process exists")
reap = _stub("collecting a child process")
start_in_group = _stub("starting a process in its own group")
stop_tree = _stub("stopping a process tree")
stop_group = _stub("stopping a process group")
wait_stopped = _stub("waiting for processes to stop")
boot_id = _stub("reading the boot id")
pid_namespace = _stub("reading the PID namespace")
process_start_time = _stub("reading a process start time")
clone_file = _stub("cloning a file")
open_pty = _stub("opening a pseudo-terminal")
window_size = _stub("reading the size of a terminal")
set_window_size = _stub("setting the size of a terminal")
take_controlling_terminal = _stub("taking a controlling terminal")
pass_typing_through = _stub("setting a terminal to pass typing through")
restore_mode = _stub("restoring the mode of a terminal")
exclude_from_backup = _stub("excluding a folder from backups")


def has_pty() -> bool:
    """Say whether this platform has pseudo-terminals.

    Returns:
        False.
    """
    return False
