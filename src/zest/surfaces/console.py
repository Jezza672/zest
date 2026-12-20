"""Writes everything the user sees on the terminal: a run's output, warnings and failures.

See wiki Architecture §7, Output and cancellation."""

import sys
import time
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, TextIO

from zest.core.encoding import Encoded
from zest.surfaces import reports

if TYPE_CHECKING:
    # The state and exec layers are imported inside the functions that need them (J45).
    from zest.exec.protocol import ErrorInfo
    from zest.session.ports import FailedRun
    from zest.state.logs import LogRecord


class Console:
    """Writes to the terminal. Only the invoker has one."""

    def __init__(self, out: TextIO | None = None, err: TextIO | None = None) -> None:
        self.out = out or sys.stdout
        self.err = err or sys.stderr

    def record(self, record: LogRecord) -> None:
        """Show one log record of a named task. Output marked quiet isn't shown."""
        # Kept off the fast path (J45): zest.state.
        from zest.state import logs

        if record.quiet:
            return
        if record.kind == logs.LogKind.WARNING:
            self.warning(record.data.decode(errors="replace"))
        elif record.kind == logs.LogKind.STDOUT:
            self._write(self.out, record.data)
        elif record.kind == logs.LogKind.STDERR:
            self._write(self.err, record.data)

    def show_log(self, records: Iterable[LogRecord]) -> None:
        """Show a stored log in full: output marked quiet is included."""
        # Kept off the fast path (J45): zest.state.
        from zest.state import logs

        for record in records:
            if record.kind == logs.LogKind.WARNING:
                self.warning(record.data.decode(errors="replace"))
            elif record.kind in (logs.LogKind.STDOUT, logs.LogKind.QUIET_STDOUT):
                self._write(self.out, record.data)
            else:
                self._write(self.err, record.data)

    def _write(self, stream: TextIO, data: bytes) -> None:
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            stream.flush()
            buffer.write(data)
            buffer.flush()
        else:
            stream.write(data.decode(errors="replace"))
            stream.flush()

    def warning(self, text: str) -> None:
        self.out.flush()
        self.err.write(f"warning: {text}\n")
        self.err.flush()

    def error(self, text: str) -> None:
        self.out.flush()
        first, _, rest = text.partition("\n")
        self.err.write(f"error: {first}\n")
        if rest:
            self.err.write(rest.rstrip("\n") + "\n")
        self.err.flush()

    def _arrows(self, text: str) -> str:
        """`text`, with the arrows of a failure chain spelled `->` when the terminal can't show them."""
        try:
            "\u2192".encode(getattr(self.err, "encoding", None) or "ascii")
        except UnicodeEncodeError, LookupError:
            return text.replace("\u2192", "->")
        return text

    def failure(self, name: str, error: ErrorInfo, rerun: str) -> None:
        """A task failed: its traceback, or only its message for `TaskFailed`, then the rerun command."""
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
        """A run failed: show its chain, its error and the command that runs it again, then the requested
        tasks that couldn't run because of it."""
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
        """A run was restored, or was already up to date: show it with when it ran and the time it saved."""
        self.restored(reports.run_label(task, own), started, saved)

    def restored(self, label: str, started: float, saved: float) -> None:
        """A run was restored, or was already up to date: `synth (top=soc)  restored — ran 3 days ago, saved 2h04m`."""
        self.out.write(f"{label}  restored \u2014 ran {_ago(started)}, saved {_duration(saved)}\n")
        self.out.flush()

    def not_run(self, chain: str) -> None:
        """A requested task couldn't run because something it depends on failed."""
        self.out.flush()
        self.err.write(f"{self._arrows(chain)} not run\n")
        self.err.flush()

    def text(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()


def _duration(seconds: float) -> str:
    """A length of time as `0s`, `45s`, `3m12s` or `2h04m`."""
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def _ago(started: float) -> str:
    """When a run started, as `5 seconds ago`, `5 minutes ago`, `2 hours ago` or `3 days ago`."""
    seconds = max(0, round(time.time() - started))
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        if seconds >= size or size == 1:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    raise AssertionError("unreachable")
