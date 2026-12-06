"""The job runtime, shared by `_worker` and `_job` (architecture.md §7).

A work item runs by setting the working directory, capturing output into the log, calling the task and
reporting the result.
"""

import os
import pickle
import shutil
import tempfile
import time

from zest.exec import capture
from zest.exec.protocol import FAILED, OK, ErrorInfo, ResultEnvelope, WorkItem
from zest.frontend import loader, points
from zest.frontend.declarations import TaskFailed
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
            raise LookupError(f"{locator.module} isn't among the Zestfiles this item was sent with")
        decl = loader.find(loaded, locator.name)
        if decl is None:
            raise LookupError(f"{locator.module} has no task `{locator.name}`")
        return loaded, decl

    def _task(self, item: WorkItem):
        return self._locate(item)[1].fn

    def _call(self, item: WorkItem):
        """Call the task with the values the invoker converted and the results of its dependencies.

        `inputs` maps a parameter to ("one", result) for a single dependency result, or to
        ("many", fields, ((point, result), ...)) for a fan-out, whose mapping is made here so that its
        keys are the named tuples of `frontend.points`. A result is None when the dependency returned
        nothing that was kept, and is otherwise pickled.
        """
        from pathlib import Path

        from zest.frontend import types, values

        loaded, decl = self._locate(item)
        given = {}
        for name, payload, raw in item.values:
            if payload is not None:
                given[name] = pickle.loads(payload)
            else:
                text, base, fixed = raw
                given[name] = values.reconvert(loaded, decl, name, text, base, pickle.loads(fixed))
        for name, spec in (pickle.loads(item.inputs) if item.inputs else {}).items():
            if spec[0] == "one":
                given[name] = _unpickle(spec[1])
            else:
                _, fields, pairs = spec
                key = points.key_class(tuple(fields))
                given[name] = points.PointMap({key(*point): _unpickle(result) for point, result in pairs})
        for name, path in item.outs:
            os.makedirs(path, exist_ok=True)
            given[name] = Path(path)
        code = decl.fn.__code__
        accepted = code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]
        given = {name: value for name, value in given.items() if name in accepted}
        scratch = []
        try:
            for name in item.scratch:
                directory = tempfile.mkdtemp(prefix="zest-scratch-")
                scratch.append(directory)
                given[name] = Path(directory)
            return types.call_task(decl.fn, given, tuple(pickle.loads(a) for a in item.args))
        finally:
            for directory in scratch:
                shutil.rmtree(directory, ignore_errors=True)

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
                    os.chdir(item.task.locator.directory or os.path.dirname(item.task.locator.zestfile))
                    base = os.getcwd()
                    result = self._call(item)
                    try:
                        value = dump_result(result, base)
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


def dump_result(result: object, base: str) -> bytes:
    """The pickled form of a task's or source's return value. A relative `Path` in it is made absolute and
    normalised against `base`, the directory the code ran in, so that it names the same file wherever it is
    read. A `PurePath` is left as it is."""
    import io
    import pathlib

    class Pickler(pickle.Pickler):
        def reducer_override(self, obj):
            if isinstance(obj, pathlib.Path) and not obj.is_absolute():
                return type(obj), (os.path.normpath(os.path.join(base, obj)),)
            return NotImplemented

    buffer = io.BytesIO()
    Pickler(buffer).dump(result)
    return buffer.getvalue()


def _unpickle(data: bytes | None):
    return None if data is None else pickle.loads(data)


def _traceback(error: BaseException) -> str:
    import traceback

    # Zest's own frames (the runtime calling the task, or a task called as a function) aren't the task's
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep

    def trim(exception: traceback.TracebackException) -> None:
        kept = [f for f in exception.stack if not os.path.abspath(f.filename).startswith(package)]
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
