"""Capturing a run's output into its log (wiki Architecture §7, *Job runtime*, step 2, and J39).

File descriptors 1 and 2 are pointed at pipes for the length of an item. A thread frames what arrives into
the log, so output from `print`, `sh` and any child process is captured as it happens. `sh(quiet=True)`
writes its output to the log directly, marked as not for display. Warnings are log records too.

An interactive run on a terminal is captured by `TerminalCapture` instead: descriptors 0, 1 and 2 are the slave
side of a pseudo-terminal, and a thread copies what the task shows to the user's terminal and into the log, and
what the user types to the task.
"""

import contextlib
import os
import selectors
import sys
import threading
from typing import Self

from zest.platform import adapter
from zest.state import logs

_current: Capture | None = None

_POLL_SECONDS = 0.25
"""The longest a terminal capture goes without looking for a change of the terminal's size."""


def current() -> Capture | None:
    """Return the capture of the run in progress, or None when output isn't being captured."""
    return _current


def has_terminal() -> bool:
    """Say whether this process has a terminal for an interactive run: standard input and output are terminals.

    Returns:
        True when both are terminals and the platform has pseudo-terminals.
    """
    return adapter.has_pty() and os.isatty(0) and os.isatty(1)


def pass_typing_through(fd: int) -> list:
    """Set the user's terminal to hand typed characters on as they come, without echoing them, so that they reach a run.

    Ctrl-C still interrupts Zest.

    Args:
        fd: A descriptor of the terminal.

    Returns:
        The terminal's settings from before, for `restore_mode`.

    Raises:
        OSError: The descriptor isn't a terminal, or the platform has none.
    """
    return adapter.pass_typing_through(fd)


def restore_mode(fd: int, mode: list) -> None:
    """Put the user's terminal's settings back after `pass_typing_through`.

    Args:
        fd: A descriptor of the terminal.
        mode: What `pass_typing_through` returned.

    Raises:
        OSError: The settings can't be restored.
    """
    adapter.restore_mode(fd, mode)


def capture_for(log_path: str, interactive: bool) -> Capture:
    """Choose how the output of a run is captured.

    Args:
        log_path: The file the log records are written to.
        interactive: Whether the run is interactive.

    Returns:
        A `TerminalCapture` for an interactive run when the process has a terminal. A `Capture` that gives the run
        no standard input, so that a tool reading it sees end of file, for an interactive run without one. A
        plain `Capture` otherwise.
    """
    if not interactive:
        return Capture(log_path)
    if has_terminal():
        return TerminalCapture(log_path)
    return Capture(log_path, no_input=True)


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

    def __init__(self, log_path: str, no_input: bool = False) -> None:
        """Open the log file.

        Args:
            log_path: The file the log records are written to.
            no_input: Make standard input an empty file while capturing, so that a program that reads it gets end
                of file.
        """
        self.log_path = log_path
        self.no_input = no_input
        self.writer = logs.LogWriter(log_path)
        self.warnings: list[str] = []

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
        self._saved = {fd: os.dup(fd) for fd in ((0, 1, 2) if self.no_input else (1, 2))}
        if self.no_input:
            with open(os.devnull, "rb") as empty:
                os.dup2(empty.fileno(), 0)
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
            pass  # a stream that is closed or whose reader is gone has nothing left to flush
        for fd, saved in self._saved.items():
            os.dup2(saved, fd)
            os.close(saved)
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


class TerminalCapture(Capture):
    """Captures an interactive run that has the user's terminal.

    While the `with` block runs, descriptors 0, 1 and 2 are the slave side of a pseudo-terminal, so the task and the
    programs it starts see a terminal, whose size follows the user's. A thread copies what the task shows to the
    user's terminal and into the log, and copies what the user types to the task. The pseudo-terminal is the
    controlling terminal of the process when the process leads its session, so that the programs the task starts
    belong to it. Ctrl-C isn't passed on: it interrupts the invoker, which cancels the run.
    """

    def __enter__(self) -> Self:
        """Give the process a pseudo-terminal as its standard input, output and error, and start copying.

        Returns:
            This capture, so `with TerminalCapture(path) as cap` binds it.
        """
        global _current
        _current = self
        sys.stdout.flush()
        sys.stderr.flush()
        self._master, slave = adapter.open_pty()
        self._shown = os.dup(1)
        self._typed = os.dup(0)
        self._copy_size()
        self._originals = (os.dup(0), os.dup(1), os.dup(2))
        for fd in (0, 1, 2):
            os.dup2(slave, fd)
        os.close(slave)
        with contextlib.suppress(OSError):
            # Only a session leader without a controlling terminal can take one.
            adapter.take_controlling_terminal(0)
        self._wake_r, self._wake_w = os.pipe()
        self._thread = threading.Thread(target=self._copy, name="zest-terminal", daemon=True)
        self._thread.start()
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError):
                reconfigure(line_buffering=True)
        return self

    def __exit__(self, *exc: object) -> None:
        """Give standard input, output and error back to the user's terminal, finish copying and close the log.

        Args:
            *exc: The exception raised in the `with` block, if any. It isn't handled.
        """
        global _current
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except OSError, ValueError:
            pass  # a stream that is closed or whose reader is gone has nothing left to flush
        for fd, saved in zip((0, 1, 2), self._originals, strict=True):
            os.dup2(saved, fd)
            os.close(saved)
        os.write(self._wake_w, b"x")
        self._thread.join()
        for fd in (self._master, self._shown, self._typed, self._wake_r, self._wake_w):
            os.close(fd)
        self.writer.close()
        _current = None

    def _copy_size(self) -> None:
        """Make the pseudo-terminal the size of the user's terminal, when the user's terminal has one."""
        with contextlib.suppress(OSError):
            rows, columns = adapter.window_size(self._shown)
            if rows or columns:
                adapter.set_window_size(self._master, rows, columns)

    def _copy(self) -> None:
        """Copy output to the user's terminal and the log, and typing to the task, until the capture stops.

        It runs on the capture's thread. The pseudo-terminal takes the user's terminal's size each time the loop
        wakes, which is at least every quarter of a second. When the wake pipe is signalled it copies what the task has already written and returns.
        """
        sel = selectors.DefaultSelector()
        sel.register(self._master, selectors.EVENT_READ, "output")
        sel.register(self._typed, selectors.EVENT_READ, "typing")
        sel.register(self._wake_r, selectors.EVENT_READ, "stop")
        stopping = False
        while True:
            ready = sel.select(timeout=0 if stopping else _POLL_SECONDS)
            if stopping and not ready:
                break
            self._copy_size()
            if not ready:
                continue
            for key, _ in ready:
                match key.data:
                    case "stop":
                        stopping = True
                        sel.unregister(key.fileobj)
                    case "output":
                        if not self._show(self._read(key.fd)):
                            sel.unregister(key.fileobj)
                            stopping = True
                    case "typing":
                        data = self._read(key.fd)
                        if data:
                            self._send(data)
                        else:
                            sel.unregister(key.fileobj)  # the user's input ended
            if not sel.get_map():
                break
        sel.close()

    def _read(self, fd: int) -> bytes:
        """Read what a descriptor has, treating a closed pseudo-terminal as the end of the data.

        Args:
            fd: The descriptor to read.

        Returns:
            The bytes read; empty at the end of the data.
        """
        try:
            return os.read(fd, 65536)
        except OSError:
            return b""  # Linux reports a pseudo-terminal with no slave left as an error

    def _show(self, data: bytes) -> bool:
        """Write what the task showed to the user's terminal and the log.

        Args:
            data: What the pseudo-terminal produced.

        Returns:
            False when there was nothing to show because the pseudo-terminal has closed.
        """
        if not data:
            return False
        with contextlib.suppress(OSError):
            _write_all(self._shown, data)
        self.writer.write(logs.LogKind.STDOUT, data.replace(b"\r\n", b"\n"))
        return True

    def _send(self, data: bytes) -> None:
        """Pass what the user typed to the task.

        Args:
            data: The bytes read from the user's terminal.
        """
        with contextlib.suppress(OSError):
            _write_all(self._master, data)


def _write_all(fd: int, data: bytes) -> None:
    """Write all of `data` to a descriptor.

    Args:
        fd: The descriptor.
        data: The bytes to write.

    Raises:
        OSError: The descriptor can't be written.
    """
    while data:
        data = data[os.write(fd, data) :]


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
