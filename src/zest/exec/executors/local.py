"""The local executor: a pool of local workers, each running one item at a time (J2)."""

import contextlib
import os
import pickle
import selectors
import subprocess
import sys

from zest.exec import procs, protocol
from zest.exec.executors.base import End, Handle
from zest.exec.protocol import WorkItem
from zest.state.layout import Layout

_ERR_TAIL = 4000  # bytes of a dead worker's stderr that go into the failure message


class _Worker:
    def __init__(self, proc: subprocess.Popen, err_path: str) -> None:
        assert proc.stdin is not None and proc.stdout is not None
        self.proc = proc
        self.stdin = proc.stdin
        self.stdout = proc.stdout
        self.err_path = err_path
        self.buffer = protocol.FrameBuffer()
        self.handle: Handle | None = None


class LocalExecutor:
    """Runs work items in worker processes on this machine, one item at a time in each worker."""

    name = "local"

    def __init__(self, layout: Layout, invocation: str, root: str, python: str | None = None) -> None:
        """Prepares the executor without starting a worker.

        Args:
            layout: The `.zest/` layout, which gives the directory for worker error output.
            invocation: The id of the invocation, used to name that directory.
            root: The project root, which workers run in.
            python: The interpreter that runs workers. The one running Zest when omitted.
        """
        self.layout = layout
        self.invocation = invocation
        self.root = root
        self.python = python or sys.executable
        self._workers: list[_Worker] = []
        self._sel = selectors.DefaultSelector()
        self._next = 0
        self._spawned = 0

    def prestart(self) -> None:
        """Start the first worker, so its start-up overlaps loading (wiki Architecture §1)."""
        if not self._workers:
            self._spawn()

    def _spawn(self) -> _Worker:
        run_dir = self.layout.run_dir(self.invocation)
        os.makedirs(run_dir, exist_ok=True)
        self._spawned += 1
        err_path = os.path.join(run_dir, f"worker-{self._spawned}.err")
        # The worker's stdin and stdout carry the protocol, and its stderr goes to a file whose tail is shown if it
        # dies. Only the invoker's console writes to the terminal.
        with open(err_path, "wb") as err:
            proc = procs.popen_in_group(
                [self.python, "-m", "zest._worker", self.root],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=err,
                cwd=self.root,
                close_fds=True,
            )
        worker = _Worker(proc, err_path)
        os.set_blocking(worker.stdout.fileno(), False)
        self._sel.register(worker.stdout, selectors.EVENT_READ, worker)
        self._write(worker, protocol.header_line(self.root))
        self._workers.append(worker)
        return worker

    def _write(self, worker: _Worker, data: bytes) -> bool:
        try:
            worker.stdin.write(data)
            worker.stdin.flush()
            return True
        except OSError:
            return False

    def start(self, item: WorkItem, amounts: dict | None = None) -> Handle:
        """Sends `item` to an idle worker, starting a worker when none is idle.

        Args:
            item: The work item to run.
            amounts: The resources the item uses. The local executor ignores them.

        Returns:
            The handle that `poll` reports the item's end under.
        """
        worker = next(
            (w for w in self._workers if w.handle is None and w.proc.returncode is None),
            None,
        )
        if worker is None:
            worker = self._spawn()
        self._next += 1
        handle = Handle(self._next, item)
        frame = protocol.encode_frame(pickle.dumps(item))
        if not self._write(worker, frame):
            # the idle worker had died: collect it and send the item to a new one
            self._died(worker)
            worker = self._spawn()
            self._write(worker, frame)
        worker.handle = handle
        return handle

    def poll(self, timeout: float) -> list[End]:
        """Reads what workers have written and returns the items that ended.

        Args:
            timeout: The longest time to wait, in seconds.

        Returns:
            One `End` for each item whose worker sent its result or died.
        """
        ends: list[End] = []
        if not any(w.handle for w in self._workers):
            return ends
        for key, _ in self._sel.select(timeout):
            worker: _Worker = key.data
            try:
                data = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if data:
                for frame in worker.buffer.feed(data):
                    envelope = pickle.loads(frame)
                    if worker.handle is not None:
                        ends.append(End(worker.handle, envelope))
                        worker.handle = None
            else:
                ends.extend(self._died(worker))
        return ends

    def _died(self, worker: _Worker) -> list[End]:
        self._sel.unregister(worker.stdout)
        procs.stop(worker.proc, grace=1.0)
        self._workers.remove(worker)
        detail = _stderr_tail(worker.err_path)
        _close_pipes(worker)
        handle, worker.handle = worker.handle, None
        if handle is None:
            return []
        return [End(handle, None, worker.proc.returncode, detail)]

    def cancel(self, handle: Handle) -> None:
        """Stops the worker that runs the item behind `handle`.

        Args:
            handle: The handle `start` returned for the item.
        """
        for worker in list(self._workers):
            if worker.handle is handle:
                self._sel.unregister(worker.stdout)
                procs.stop(worker.proc)
                self._workers.remove(worker)
                _close_pipes(worker)

    def close(self, stop: bool = False) -> None:
        """End the workers: ask them to finish by closing their input, or stop them and their processes.

        If an interruption arrives while waiting, every worker that remains is stopped before it propagates.
        """
        workers = list(self._workers)
        try:
            for index, worker in enumerate(workers):
                try:
                    self._release(worker, stop)
                except BaseException:
                    for rest in workers[index + 1 :]:
                        self._release(rest, True)
                    raise
        finally:
            self._workers.clear()
            self._sel.close()

    def _release(self, worker: _Worker, stop: bool) -> None:
        with contextlib.suppress(KeyError, ValueError):
            self._sel.unregister(worker.stdout)
        try:
            if stop or worker.handle is not None:
                procs.stop(worker.proc)
            else:
                try:
                    with contextlib.suppress(OSError):
                        worker.stdin.close()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        worker.proc.wait(timeout=5)
                finally:
                    procs.stop(worker.proc)
        finally:
            _close_pipes(worker)


def _close_pipes(worker: _Worker) -> None:
    for pipe in (worker.stdin, worker.stdout):
        with contextlib.suppress(OSError):
            pipe.close()


def _stderr_tail(path: str) -> str:
    """The last part of a worker's stderr file, or an empty string when there is none."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - _ERR_TAIL))
            return f.read().decode(errors="replace").strip()
    except OSError:
        return ""
