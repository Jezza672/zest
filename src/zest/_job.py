"""Farm job process: runs the work items of a spec file, usually on a farm machine.

An executor starts it as `<python> -m zest._job <spec>`, where `<spec>` is a spec file in
`.zest/runs/<invocation>/` of the project (wiki Architecture §7, *Job runtime*, and J4). The job runs each item
with the runtime that local workers use, writes the result file next to the spec, and exits 0 when every item
succeeded and 1 when one failed. It stops itself, exiting 130, when the invocation's cancel marker appears or its
run directory is gone (J40).
"""

import os
import signal
import sys
import threading
import time
from types import FrameType
from typing import NoReturn

from zest.exec import procs, protocol, runtime
from zest.state import claims

CANCELLED = 130
"""The exit status of a job that stopped because the invocation was cancelled."""

WATCH_INTERVAL = 1.0
"""How often, in seconds, the job looks for the cancel marker."""

STOP_GRACE = 5.0
"""How long, in seconds, a stop that comes from the watching thread waits for the main thread to end the task before it
gives the claims back and ends the job anyway. A task that is blocked in a system call doesn't see the stop sooner."""

_stopping = threading.Event()


def main(argv: list[str] | None = None) -> int:
    """Run the work items of a spec file and write their results.

    Args:
        argv: The command-line arguments after the program name: the absolute path of the spec file. Defaults to
            `sys.argv[1:]`.

    Returns:
        0 when every item succeeded; 1 when an item failed or the result can't be written; 2 when the arguments,
        the spec's place or its header are wrong; 130 when the invocation was cancelled before an item started.
        A cancellation while an item runs stops the process.
    """
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("zest._job is started by zest, not by hand", file=sys.stderr)
        return 2
    spec = os.path.abspath(argv[0])
    run_dir = os.path.dirname(spec)
    root = _project_of(run_dir)
    if root is None:
        print(f"zest._job: {spec} isn't in a project's .zest/runs/ directory", file=sys.stderr)
        return 2
    try:
        items = protocol.read_spec(spec, root)
    except FileNotFoundError:
        if os.path.isdir(run_dir):
            print(f"zest._job: the spec file {spec} doesn't exist", file=sys.stderr)
            return 2
        print("zest._job: the run directory is gone, so the invocation was cancelled", file=sys.stderr)
        return CANCELLED
    except protocol.HeaderError as e:
        print(f"zest._job: {e}", file=sys.stderr)
        return 2
    procs.subreap()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _on_signal)
    threading.Thread(target=_watch, args=(run_dir,), name="zest-job-watch", daemon=True).start()
    rt = runtime.Runtime(root)
    envelopes = []
    for item in items:
        if _cancelled(run_dir):
            rt.close()
            print("zest._job: the invocation was cancelled", file=sys.stderr)
            return CANCELLED
        try:
            envelopes.append(rt.run(item))
        except procs.Halted:
            _end_stopped()  # the stop arrived between two items
        if _stopping.is_set():
            _end_stopped()
    rt.close()
    try:
        protocol.write_result(protocol.result_path(spec), envelopes)
    except OSError as e:
        print(f"zest._job: can't write the result: {e.strerror or e}", file=sys.stderr)
        return 1
    return 0 if all(e.status == protocol.Status.OK for e in envelopes) else 1


def _project_of(run_dir: str) -> str | None:
    """Find the project root from the run directory a spec is in.

    Args:
        run_dir: The directory of the spec file.

    Returns:
        The project root, when `run_dir` is `<root>/.zest/runs/<invocation>`; None otherwise.
    """
    runs = os.path.dirname(run_dir)
    zest = os.path.dirname(runs)
    if os.path.basename(runs) != "runs" or os.path.basename(zest) != ".zest":
        return None
    return os.path.dirname(zest)


def _cancelled(run_dir: str) -> bool:
    """Say whether the invocation was cancelled.

    Args:
        run_dir: The invocation's run directory.

    Returns:
        True when the run directory is gone or holds the cancel marker.
    """
    return not os.path.isdir(run_dir) or os.path.exists(os.path.join(run_dir, protocol.CANCEL_MARKER))


def _watch(run_dir: str) -> NoReturn:
    """Stop the job when the invocation is cancelled, which its cancel marker or a missing run directory says.

    Runs on a thread of its own for the length of the job.

    Args:
        run_dir: The invocation's run directory.
    """
    while True:
        time.sleep(WATCH_INTERVAL)
        if _cancelled(run_dir):
            _stop()


def _on_signal(signum: int, frame: FrameType | None) -> NoReturn:
    """Stop the job when it is told to end.

    Args:
        signum: The signal.
        frame: The frame it interrupted, which isn't used.
    """
    _stop()


def _stop() -> NoReturn:
    """Stop the running task, then end the job without storing anything.

    The task's commands and processes are stopped first, and the job ends only after the task has, so that its
    claims aren't given back while it still writes. On the main thread, which runs the task, the stop is raised
    there and the runtime ends the item. From another thread, the main thread is interrupted and given
    `STOP_GRACE` seconds to end the job itself.
    """
    _stopping.set()
    procs.refuse_commands()
    if threading.current_thread() is threading.main_thread():
        procs.halt()
        raise procs.Halted
    main = threading.main_thread().ident
    if main is not None:
        procs.interrupt(main)
    try:
        procs.halt()
        time.sleep(STOP_GRACE)
        claims.abandon()
    finally:
        _exit()


def _end_stopped() -> NoReturn:
    """End the job after a stop, once the runtime has stopped the task and given its claims back."""
    try:
        claims.abandon()
    finally:
        _exit()


def _exit() -> NoReturn:
    """End the process at once, without waiting for threads a task started."""
    sys.stderr.flush()
    os._exit(CANCELLED)


if __name__ == "__main__":
    sys.exit(main())
