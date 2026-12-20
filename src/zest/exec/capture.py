"""Capturing a run's output into its log (wiki Architecture §7, *Job runtime*, step 2, and J39).

File descriptors 1 and 2 are pointed at pipes for the length of an item. A thread frames what arrives into
the log, so output from `print`, `sh` and any child process is captured as it happens. `sh(quiet=True)`
writes its output to the log directly, marked as not for display. Warnings are log records too.
"""

import contextlib
import os
import selectors
import sys
import threading
from typing import Self

from zest.state import logs

_current: Capture | None = None


def current() -> Capture | None:
    """Return the capture of the run in progress, or None when output isn't being captured."""
    return _current


def warn(text: str) -> None:
    """Record a warning from the run, which the console prints as `warning: ...`.

    Without an active capture the warning goes to standard error.

    Args:
        text: The warning, without the `warning:` prefix.
    """
    cap = _current
    if cap is None:
        print(f"warning: {text}", file=sys.stderr)
    else:
        cap.warnings.append(text)
        cap.writer.write(logs.LogKind.WARNING, text.encode())


class Capture:
    """Records the stdout and stderr of a task into the log file at `log_path` while the `with` block runs.

    File descriptors 1 and 2 are redirected, so output from child processes and C code is recorded too. At most one
    `Capture` is active at a time; `warn` adds its warnings to the active one.
    """

    def __init__(self, log_path: str) -> None:
        """Open the log file.

        Args:
            log_path: The file the log records are written to.
        """
        self.log_path = log_path
        self.writer = logs.LogWriter(log_path)
        self.warnings: list[str] = []
        self._saved: tuple[int, int] | None = None

    def __enter__(self) -> Self:
        """Start capturing the process's standard output and error into the log.

        Returns:
            This capture, so `with Capture(path) as cap` binds it.
        """
        global _current
        _current = self
        sys.stdout.flush()
        sys.stderr.flush()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        self._wake_r, self._wake_w = os.pipe()
        self._saved = (os.dup(1), os.dup(2))
        os.dup2(out_w, 1)
        os.dup2(err_w, 2)
        os.close(out_w)
        os.close(err_w)
        for fd in (out_r, err_r, self._wake_r):
            os.set_blocking(fd, False)
        self._readers = {out_r: logs.LogKind.STDOUT, err_r: logs.LogKind.STDERR}
        self._thread = threading.Thread(target=self._pump, name="zest-capture", daemon=True)
        self._thread.start()
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError):
                reconfigure(line_buffering=True)
        return self

    def __exit__(self, *exc: object) -> None:
        """Stop capturing, restores standard output and error and closes the log.

        Args:
            *exc: The exception raised in the `with` block, if any. It isn't handled.
        """
        global _current
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except OSError, ValueError:
            pass
        assert self._saved is not None
        os.dup2(self._saved[0], 1)
        os.dup2(self._saved[1], 2)
        os.close(self._saved[0])
        os.close(self._saved[1])
        os.write(self._wake_w, b"x")
        self._thread.join()
        for fd in (*self._readers, self._wake_r, self._wake_w):
            os.close(fd)
        self.writer.close()
        _current = None

    def _pump(self) -> None:
        """Copy what the captured descriptors receive into the log, until the capture stops.

        It runs on the capture's thread. When the wake pipe is signalled it reads what is left and returns.
        """
        sel = selectors.DefaultSelector()
        for fd, kind in self._readers.items():
            sel.register(fd, selectors.EVENT_READ, kind)
        sel.register(self._wake_r, selectors.EVENT_READ, None)
        stopping = False
        while sel.get_map():
            ready = sel.select(timeout=None if not stopping else 0)
            if stopping and not ready:
                break
            for key, _ in ready:
                if key.data is None:
                    stopping = True
                    sel.unregister(key.fileobj)
                    continue
                try:
                    data = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if data:
                    self.writer.write(key.data, data)
                else:
                    sel.unregister(key.fileobj)
        sel.close()


def write_quiet(stream: bytes, data: bytes) -> None:
    """Write output to the log without displaying it.

    Does nothing when no capture is active.

    Args:
        stream: The stream the output belongs to: `logs.LogKind.STDOUT` or `logs.LogKind.STDERR`.
        data: The bytes to record.
    """
    cap = _current
    if cap is not None:
        cap.writer.write(
            logs.LogKind.QUIET_STDOUT if stream == logs.LogKind.STDOUT else logs.LogKind.QUIET_STDERR, data
        )
