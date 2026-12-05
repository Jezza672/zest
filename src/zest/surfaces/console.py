"""The one writer: a run's output, warnings, and failures (architecture.md §7, Output and cancellation)."""

import sys


class Console:
    """Writes to the terminal. Only the invoker has one."""

    def __init__(self, out=None, err=None):
        self.out = out or sys.stdout
        self.err = err or sys.stderr

    def record(self, record) -> None:
        """Show one log record of a named task. Output marked quiet isn't shown."""
        from zest.state import (
            logs,  # loaded only when a task runs: the fast path doesn't import state
        )

        if record.quiet:
            return
        if record.kind == logs.WARNING:
            self.warning(record.data.decode(errors="replace"))
        elif record.kind == logs.STDOUT:
            self._write(self.out, record.data)
        elif record.kind == logs.STDERR:
            self._write(self.err, record.data)

    def _write(self, stream, data: bytes) -> None:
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

    def failure(self, name: str, error, rerun: str) -> None:
        """A task failed: its traceback, or only its message for `TaskFailed`, then the rerun command."""
        self.out.flush()
        if error.traceback:
            self.err.write(error.traceback.rstrip("\n") + "\n")
            self.err.write(f"{name} failed\n")
        else:
            self.err.write(f"{name} failed: {error.message}\n")
        self.err.write(f"  rerun with: {rerun}\n")
        self.err.flush()

    def text(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()
