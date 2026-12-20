"""The Windows adapter: every operation raises PlatformError."""

from collections.abc import Callable
from typing import Never

from zest.platform import unsupported


def _stub(operation: str) -> Callable[..., Never]:
    def fail(*args: object, **kwargs: object) -> Never:
        raise unsupported("Windows", operation)

    fail.__name__ = operation.replace(" ", "_")
    return fail


become_subreaper = _stub("becoming a subreaper")
descendants = _stub("listing child processes")
is_alive = _stub("checking whether a process is alive")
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
exclude_from_backup = _stub("excluding a folder from backups")
