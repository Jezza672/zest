"""The job runtime, shared by `_worker` and `_job` (architecture.md §7).

A work item runs by setting the working directory, capturing output into the log, calling the task and
reporting the result.
"""

import os
import pickle
import time

from zest.exec import capture
from zest.exec.protocol import FAILED, OK, ErrorInfo, ResultEnvelope, WorkItem
from zest.frontend import loader
from zest.frontend.declarations import TaskDecl, TaskFailed
from zest.state import layout as state_layout


class Runtime:
    """Runs work items one at a time, keeping the Zestfiles it has loaded by their source digest."""

    def __init__(self, root: str):
        self.root = root
        self.layout = state_layout.Layout(root)
        self._loaded: dict[str, loader.LoadedZestfile] = {}

    def _locate(self, item: WorkItem):
        locator = item.task.locator
        loaded = None
        for snap in item.task.snapshots:
            found = self._loaded.get(snap.digest)
            if found is None:
                source = state_layout.read_snapshot(self.layout, snap.digest)
                found = loader.load_snapshot(self.root, snap.path, snap.digest, source)
                self._loaded[snap.digest] = found
            if snap.module == locator.module:
                loaded = found
        if loaded is None:
            raise LookupError(
                f"{locator.module} isn't among the Zestfiles this item was sent with"
            )
        decl = loaded.tasks.get(locator.name)
        if not isinstance(decl, TaskDecl):
            raise LookupError(f"{locator.module} has no task `{locator.name}`")  # noqa: TRY004 -- a missing name
        return loaded, decl

    def _task(self, item: WorkItem):
        return self._locate(item)[1].fn

    def _call(self, item: WorkItem):
        """Call the task with the values the invoker converted."""
        from pathlib import Path

        from zest.frontend import types, values

        loaded, decl = self._locate(item)
        given = {}
        for name, payload, raw in item.values:
            if payload is not None:
                given[name] = pickle.loads(payload)
            else:
                text, base, fixed = raw
                given[name] = values.reconvert(
                    loaded, decl, name, text, base, pickle.loads(fixed)
                )
        for name, path in item.outs:
            os.makedirs(path, exist_ok=True)
            given[name] = Path(path)
        return types.call_task(
            decl.fn, given, tuple(pickle.loads(a) for a in item.args)
        )

    def run(self, item: WorkItem) -> ResultEnvelope:
        started = time.time()
        t0 = time.perf_counter()
        saved_env = dict(os.environ)
        saved_cwd = os.getcwd()
        value = None
        error = None
        warnings: tuple = ()
        try:
            with capture.Capture(item.log) as cap:
                try:
                    os.chdir(os.path.dirname(item.task.locator.zestfile))
                    result = self._call(item)
                    try:
                        value = pickle.dumps(result)
                    except Exception as e:  # noqa: BLE001 -- any pickling failure is reported
                        name = item.task.locator.name
                        error = ErrorInfo(
                            "PicklingError",
                            f"the return value of `{name}` can't be pickled: {e}. "
                            "Return values must be picklable, because they may be cached or passed between processes",
                            "",
                            True,
                        )
                except TaskFailed as e:
                    error = ErrorInfo("TaskFailed", str(e), "", True)
                except BaseException as e:  # noqa: BLE001 -- a task may fail with anything
                    error = ErrorInfo(type(e).__name__, str(e), _traceback(e), False)
                warnings = tuple(cap.warnings)
        finally:
            _restore(saved_env, saved_cwd)
        status = OK if error is None else FAILED
        return ResultEnvelope(
            run=item.run,
            status=status,
            value=value,
            error=error,
            warnings=warnings,
            started=started,
            duration=time.perf_counter() - t0,
        )


def _traceback(error: BaseException) -> str:
    import traceback

    # Zest's own frames (the runtime calling the task, or a task called as a function) aren't the task's
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep

    def trim(exception: traceback.TracebackException) -> None:
        kept = [
            f
            for f in exception.stack
            if not os.path.abspath(f.filename).startswith(package)
        ]
        if kept:
            exception.stack = traceback.StackSummary.from_list(kept)
        for chained in (exception.__cause__, exception.__context__):
            if chained is not None:
                trim(chained)

    exception = traceback.TracebackException.from_exception(error)
    trim(exception)
    return "".join(exception.format()).rstrip()


def _restore(env: dict, cwd: str) -> None:
    if dict(os.environ) != env:
        os.environ.clear()
        os.environ.update(env)
    try:
        os.chdir(cwd)
    except OSError:
        pass
