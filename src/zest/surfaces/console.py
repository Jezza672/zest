"""Writes everything the user sees on the terminal: a run's output, warnings and failures.

The output of the tasks the command line names is shown as it is written, with the task's name and values at the
start of each line while more than one of them runs. The output of any other task is held back and shown only
when that task fails. While runs execute and the error stream is a terminal, a status line at the bottom of it
lists them. See wiki Architecture §7, *Output and cancellation*.
"""

import contextlib
import os
import sys
import time
from collections.abc import Generator, Iterable, Sequence
from typing import TYPE_CHECKING, TextIO, cast

from zest.core.encoding import Encoded
from zest.surfaces import reports

if TYPE_CHECKING:
    # The state and exec layers are imported inside the functions that need them (J45).
    from zest.exec.protocol import ErrorInfo
    from zest.session.ports import FailedRun
    from zest.state.logs import LogRecord

_DEFAULT_WIDTH = 80  # columns of a terminal whose size isn't known


class _Running:
    """A run that is executing and what the console keeps for it."""

    def __init__(self, label: str, named: bool) -> None:
        """Start with no output.

        Args:
            label: The run as `reports.run_label` words it.
            named: Whether the command line named the run's task, so that its output is shown as it is written.
        """
        self.label = label
        self.named = named
        self.held: list[LogRecord] = []
        """The output records of a run that isn't named, which are shown if it fails."""
        self.partial: dict[bytes, bytes] = {}
        """The unfinished last line of each stream, while lines are shown with the run's label."""
        self.midline: set[bytes] = set()
        """The streams whose last output was written without a label and stopped before a line end."""


class _Held:
    """A stream that keeps what is written to it, to be written to the stream it stands in for later."""

    def __init__(self, real: TextIO, pieces: list[tuple[TextIO, bytes]]) -> None:
        """Stand in for a stream.

        Args:
            real: The stream whose output is being held back.
            pieces: Where what is written goes, with the stream it is for. The streams that stand in for `out` and
                `err` share it, so that their output keeps its order.
        """
        self.real = real
        self.pieces = pieces
        self.buffer = _HeldBuffer(real, pieces)
        self.encoding = getattr(real, "encoding", None) or "utf-8"

    def write(self, text: str) -> int:
        """Keep text.

        Args:
            text: What was written.

        Returns:
            The number of characters kept.
        """
        self.pieces.append((self.real, text.encode(self.encoding, errors="replace")))
        return len(text)

    def flush(self) -> None:
        """Do nothing, because held output is written when the hold ends."""

    def isatty(self) -> bool:
        """Say that this isn't a terminal, so that no status line is drawn on it.

        Returns:
            False.
        """
        return False


class _HeldBuffer:
    """The byte interface of a held stream."""

    def __init__(self, real: TextIO, pieces: list[tuple[TextIO, bytes]]) -> None:
        """Keep bytes in `pieces`.

        Args:
            real: The stream the bytes are for.
            pieces: Where the bytes go.
        """
        self._real = real
        self._pieces = pieces

    def write(self, data: bytes) -> int:
        """Keep bytes.

        Args:
            data: What was written.

        Returns:
            The number of bytes kept.
        """
        self._pieces.append((self._real, data))
        return len(data)

    def flush(self) -> None:
        """Do nothing, because held output is written when the hold ends."""


def _release(pieces: list[tuple[TextIO, bytes]]) -> None:
    """Write what was held to the streams it is for, in the order it came.

    Args:
        pieces: Each piece with its stream. It is emptied.
    """
    streams = {id(real): real for real, _ in pieces}
    for real, data in pieces:
        buffer = getattr(real, "buffer", None)
        if buffer is not None:
            real.flush()
            buffer.write(data)
        else:
            real.write(data.decode(getattr(real, "encoding", None) or "utf-8", errors="replace"))
    pieces.clear()
    for real in streams.values():
        real.flush()
        buffer = getattr(real, "buffer", None)
        if buffer is not None:
            buffer.flush()


class Console:
    """Writes to the terminal. Only the invoker has one.

    While an interactive run has the terminal, the console holds back everything it would write and puts the
    terminal in a mode where typing reaches that run. It writes what it held when that run ends.

    Attributes:
        out: The stream for normal output.
        err: The stream for warnings, errors and failures, and for the status line.
    """

    def __init__(self, out: TextIO | None = None, err: TextIO | None = None) -> None:
        """Make a console.

        Args:
            out: The stream for normal output. Defaults to `sys.stdout`.
            err: The stream for warnings, errors and failures. Defaults to `sys.stderr`.
        """
        self.out = out or sys.stdout
        self.err = err or sys.stderr
        self._runs: dict[str, _Running] = {}
        self._status_shown = False
        self._terminal_runs: set[str] = set()
        """The interactive runs that have the terminal."""
        self._held: list[_Held] = []
        """The streams standing in for `out` and `err` while an interactive run has the terminal; empty otherwise."""
        self._saved_modes: list[list] = []
        """The terminal's settings from before an interactive run took it; empty when nobody has it or it has none."""

    def close(self) -> None:
        """Take the status line off the terminal, and give the terminal back if an interactive run has it."""
        self._runs.clear()
        self._release_terminal()
        self._clear_status()

    def _take_terminal(self) -> None:
        """Hold output back and set the terminal so that typing reaches the interactive run.

        The terminal passes typed characters on as they come and doesn't echo them, because the run's own
        terminal does. Ctrl-C still interrupts Zest.
        """
        self._clear_status()
        pieces: list[tuple[TextIO, bytes]] = []
        self._held = [_Held(self.out, pieces), _Held(self.err, pieces)]
        self.out, self.err = cast(TextIO, self._held[0]), cast(TextIO, self._held[1])
        if sys.stdin.isatty():
            from zest.exec import capture  # J45: defers the platform adapter's termios

            with contextlib.suppress(OSError, ValueError):
                self._saved_modes.append(capture.pass_typing_through(sys.stdin.fileno()))

    def _release_terminal(self) -> None:
        """Restore the terminal and write what was held back while an interactive run had it."""
        if not self._held:
            return
        if self._saved_modes:
            from zest.exec import capture  # J45: defers the platform adapter's termios

            with contextlib.suppress(OSError, ValueError):
                capture.restore_mode(sys.stdin.fileno(), self._saved_modes.pop())
        out, err = self._held
        self._held = []
        self.out, self.err = out.real, err.real
        _release(out.pieces)
        self._draw_status()

    def run_started(
        self, run_id: str, task: str, own: Sequence[tuple[str, Encoded]], named: bool, terminal: bool = False
    ) -> None:
        """Take in a run that begins to execute and add it to the status line.

        Args:
            run_id: The run's id.
            task: The task's name.
            own: The values the run receives.
            named: Whether the command line named the run's task, so that its output is shown as it is written.
            terminal: Whether the run is interactive and has the terminal. Its output is on the terminal already,
                so the console doesn't show it, and holds back everything else until the run ends.
        """
        self._runs[run_id] = _Running(reports.run_label(task, own), named)
        if terminal:
            self._terminal_runs.add(run_id)
            if not self._held:
                self._take_terminal()
        self._draw_status()

    def record(self, run_id: str, record: LogRecord) -> None:
        """Show one log record of a run, or hold it back.

        Output marked quiet isn't shown. A warning is shown at once. Other output is shown as it arrives when
        the command line named the run's task, and is held until the run ends otherwise.

        Args:
            run_id: The run that wrote the record.
            record: The record to show.
        """
        # Kept off the fast path (J45): zest.state.
        from zest.state import logs

        if record.quiet:
            return
        if run_id in self._terminal_runs and record.kind != logs.LogKind.WARNING:
            return
        if record.kind == logs.LogKind.WARNING:
            self.warning(record.data.decode(errors="replace"))
            return
        running = self._runs[run_id]
        if running.named:
            self._show(running, record)
        else:
            running.held.append(record)

    def run_ended(self, run_id: str, failed: bool) -> None:
        """Take in a run that ended, and show what it wrote if it failed and the command line didn't name it.

        Args:
            run_id: The run, as `run_started` was given it. A run that never started, such as one restored from
                the cache, is ignored.
            failed: Whether the run failed.
        """
        running = self._runs.pop(run_id, None)
        if running is None:
            return
        self._terminal_runs.discard(run_id)
        if not self._terminal_runs:
            self._release_terminal()
        with self._plain():
            for kind, line in running.partial.items():
                if line:
                    self._write(self._stream_of(kind), self._prefix(running) + line + b"\n")
            if failed:
                for record in running.held:
                    self._write(self._stream_of(record.kind), record.data)

    def _prefix(self, running: _Running) -> bytes:
        """Make the text a line of a run's output starts with.

        Args:
            running: The run.

        Returns:
            The run's label and a bar.
        """
        return f"{running.label} | ".encode()

    def _several_named(self) -> bool:
        """Say whether more than one run of a named task is executing.

        Returns:
            True when each line of output shows which run wrote it.
        """
        return sum(r.named for r in self._runs.values()) > 1

    def _stream_of(self, kind: bytes) -> TextIO:
        """Find the stream a record kind is shown on.

        Args:
            kind: The record's kind.

        Returns:
            The output stream for standard output, the error stream otherwise.
        """
        # Kept off the fast path (J45): zest.state.
        from zest.state import logs

        return self.out if kind in (logs.LogKind.STDOUT, logs.LogKind.QUIET_STDOUT) else self.err

    def _show(self, running: _Running, record: LogRecord) -> None:
        """Show the output of a named run, with its label at the start of each line while several run.

        Args:
            running: The run.
            record: Its output record.
        """
        kind = record.kind
        stream = self._stream_of(kind)
        with self._plain():
            data = running.partial.pop(kind, b"") + record.data
            if not self._several_named():
                self._write(stream, data)
                if data and data.endswith(b"\n"):
                    running.midline.discard(kind)
                elif data:
                    running.midline.add(kind)
                return
            if kind in running.midline:
                # The line was started without a label, so the label starts at the next line.
                head, newline, data = data.partition(b"\n")
                self._write(stream, head + newline)
                if not newline:
                    return
                running.midline.discard(kind)
            *lines, rest = data.split(b"\n")
            running.partial[kind] = rest
            prefix = self._prefix(running)
            self._write(stream, b"".join(prefix + line + b"\n" for line in lines))

    @contextlib.contextmanager
    def _plain(self) -> Generator[None]:
        """Take the status line off the terminal while something else is written, and draw it again after.

        Yields:
            Nothing.
        """
        self._clear_status()
        try:
            yield
        finally:
            self._draw_status()

    def _clear_status(self) -> None:
        """Erase the status line when it is on the terminal."""
        if self._status_shown:
            self.err.write("\r\x1b[2K")
            self.err.flush()
            self._status_shown = False

    def _draw_status(self) -> None:
        """Show what is running on the last line of the error stream, when that is a terminal.

        The line is shortened to the terminal's width.
        """
        if not self.err.isatty():
            return
        self._clear_status()
        if not self._runs:
            return
        text = "running: " + ", ".join(r.label for r in self._runs.values())
        try:
            width = os.get_terminal_size(self.err.fileno()).columns or _DEFAULT_WIDTH  # 0 when the size isn't set
        except OSError:
            width = _DEFAULT_WIDTH
        if len(text) >= width:
            text = text[: width - 2] + "\u2026"
        self.err.write(f"\r{text}")
        self.err.flush()
        self._status_shown = True

    def show_log(self, records: Iterable[LogRecord]) -> None:
        """Show a stored log in full: output marked quiet is included.

        Args:
            records: The records of the log, in order.
        """
        # Kept off the fast path (J45): zest.state.
        from zest.state import logs

        for record in records:
            if record.kind == logs.LogKind.WARNING:
                self.warning(record.data.decode(errors="replace"))
            else:
                with self._plain():
                    self._write(self._stream_of(record.kind), record.data)

    def _write(self, stream: TextIO, data: bytes) -> None:
        """Write command output as bytes where the stream allows it, so the output isn't re-encoded.

        Args:
            stream: Where to write.
            data: What to write.
        """
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            stream.flush()
            buffer.write(data)
            buffer.flush()
        else:
            stream.write(data.decode(errors="replace"))
            stream.flush()

    def warning(self, text: str) -> None:
        """Print a warning to the error stream.

        Args:
            text: The warning, without the `warning:` prefix.
        """
        with self._plain():
            self.out.flush()
            self.err.write(f"warning: {text}\n")
            self.err.flush()

    def error(self, text: str) -> None:
        """Print an error to the error stream: its first line after `error:`, any further lines unchanged.

        Args:
            text: The message.
        """
        with self._plain():
            self.out.flush()
            first, _, rest = text.partition("\n")
            self.err.write(f"error: {first}\n")
            if rest:
                self.err.write(rest.rstrip("\n") + "\n")
            self.err.flush()

    def _arrows(self, text: str) -> str:
        """Spell the arrows of a failure chain `->` when the terminal can't show them.

        Args:
            text: The text to show.

        Returns:
            The text, with each arrow replaced when the error stream's encoding can't hold it.
        """
        try:
            "\u2192".encode(getattr(self.err, "encoding", None) or "ascii")
        except UnicodeEncodeError, LookupError:
            return text.replace("\u2192", "->")
        return text

    def failure(self, name: str, error: ErrorInfo, rerun: str) -> None:
        """Show a failed task: its traceback when it has one, otherwise only its message, then the rerun command.

        Args:
            name: The failed run, with the tasks that led to it.
            error: What the task raised.
            rerun: The command that runs it again.
        """
        with self._plain():
            self.out.flush()
            name = self._arrows(name)
            if error.traceback:
                self.err.write(error.traceback.rstrip("\n") + "\n")
                self.err.write(f"{name} failed\n")
            else:
                self.err.write(f"{name} failed: {error.message}\n")
            for note in error.notes:
                self.err.write(f"  {note}\n")
            self.err.write(f"  rerun with: {rerun}\n")
            self.err.flush()

    def run_failed(self, failure: FailedRun) -> None:
        """Show a failed run: its chain, its error and the command that runs it again.

        The requested tasks that couldn't run because of it follow.

        Args:
            failure: The failed run and what it blocked.
        """
        label = reports.run_label(failure.task, failure.own)
        rerun = failure.rerun
        self.failure(
            reports.chain_text(failure.chain, label),
            failure.error,
            reports.rerun_command(rerun.task, rerun.given, rerun.directory, rerun.passthrough),
        )
        for line in reports.not_run_lines(failure.others, label):
            self.not_run(line)

    def run_restored(self, task: str, own: Sequence[tuple[str, Encoded]], started: float, saved: float) -> None:
        """Show a run that was restored or was already up to date, with when it ran and the time it saved.

        Args:
            task: The task's name.
            own: The values the run receives.
            started: When the original run started, as seconds since the epoch.
            saved: The seconds the restore saved.
        """
        self.restored(reports.run_label(task, own), started, saved)

    def restored(self, label: str, started: float, saved: float) -> None:
        """Show a restored run: `synth (top=soc)  restored — ran 3 days ago, saved 2h04m`.

        Args:
            label: The run as `reports.run_label` words it.
            started: When the original run started, as seconds since the epoch.
            saved: The seconds the restore saved.
        """
        with self._plain():
            self.out.write(f"{label}  restored \u2014 ran {_ago(started)}, saved {_duration(saved)}\n")
            self.out.flush()

    def not_run(self, chain: str) -> None:
        """Show a requested task that couldn't run because something it depends on failed.

        Args:
            chain: The task, the tasks below it and the failed run, as `reports.chain_text` words them.
        """
        with self._plain():
            self.out.flush()
            self.err.write(f"{self._arrows(chain)} not run\n")
            self.err.flush()

    def text(self, text: str) -> None:
        """Write text to the normal output stream.

        Args:
            text: What to write, with its line ends.
        """
        with self._plain():
            self.out.write(text)
            self.out.flush()


def _duration(seconds: float) -> str:
    """Word a length of time as `0s`, `45s`, `3m12s` or `2h04m`.

    Args:
        seconds: The length in seconds.

    Returns:
        The wording.
    """
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def _ago(started: float) -> str:
    """Word when a run started, as `5 seconds ago`, `5 minutes ago`, `2 hours ago` or `3 days ago`.

    Args:
        started: The start time as seconds since the epoch.

    Returns:
        The wording, in the largest unit that fits.
    """
    seconds = max(0, round(time.time() - started))
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        if seconds >= size or size == 1:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    raise AssertionError("unreachable")
