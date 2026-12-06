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
from zest.state import manifests, restore

_Before = tuple[dict[str, manifests.FileStat], manifests.Manifest | None]
"""What a `@creates` location held before a task: its files and its manifest."""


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

    def _call(self, item: WorkItem, scratch: dict[str, str]):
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
        for name, directory in scratch.items():
            given[name] = Path(directory)
        code = decl.fn.__code__
        accepted = code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]
        given = {name: value for name, value in given.items() if name in accepted}
        return types.call_task(decl.fn, given, tuple(pickle.loads(a) for a in item.args))

    def _locations(self, item: WorkItem) -> tuple[list[str], list[str]]:
        """The output directories and the `@creates` paths of an item, each once."""
        outs = list(dict.fromkeys(path for _, path in item.outs))
        creates = list(dict.fromkeys(path for _, path in item.creates))
        return outs, creates

    def _begin(self, item: WorkItem) -> dict[str, _Before]:
        """Step 1: replace the manifests of the item's output locations with "being written", and empty each
        output directory. What the old manifest doesn't account for goes to `.zest/rescued/`, with a warning.

        Returns what each `@creates` location held before the task, by path, and its manifest, to tell what the
        task wrote.
        """
        outs, creates = self._locations(item)
        values = dict(item.keyed)
        old = {location: manifests.read(self.layout, location) for location in (*outs, *creates)}
        before = {location: (manifests.scan(location), old[location]) for location in creates}
        for location in (*outs, *creates):
            manifests.begin(self.layout, location, item.run, values.get(location, ()))
        for location in outs:
            moved = restore.empty(self.layout, location, old[location])
            if moved:
                capture.warn(_rescue_warning(item.task.locator.name, location, moved))
        return before

    def _missing_creates(self, item: WorkItem) -> ErrorInfo | None:
        """Step 4: the error for the first `@creates` path that doesn't exist after the task, or None."""
        for template, path in item.creates:
            if not os.path.lexists(path):
                return ErrorInfo(
                    "CreatesMissing",
                    f"`{item.task.locator.name}` declares `@creates({template!r})`, but `{path}` doesn't exist "
                    "after it ran. Write the file there, or correct the path in `@creates`",
                    "",
                    True,
                )
        return None

    def _end(self, item: WorkItem, before: dict[str, _Before], failed: bool) -> None:
        """Step 5: replace the manifests of the item's output locations with ones that list what is there.

        When the task failed, a `@creates` location lists only what is new or different since step 1, and what
        the old manifest accounts for, because the task may not have written anything there and the other files
        that were there aren't Zest's."""
        outs, creates = self._locations(item)
        values = dict(item.keyed)
        for location in outs:
            manifests.finish(self.layout, location, item.run, values.get(location, ()))
        for location in creates:
            held, old = before[location] if failed else (None, None)
            manifests.finish(self.layout, location, item.run, values.get(location, ()), before=held, old=old)

    def _scratch(self, item: WorkItem) -> dict[str, str]:
        """Step 1: a fresh, empty directory for each `Scratch` parameter, in `scratch-dir` or the temp directory."""
        found: dict[str, str] = {}
        parent = item.scratch_dir
        if parent is not None:
            os.makedirs(parent, exist_ok=True)
        for name in item.scratch:
            found[name] = tempfile.mkdtemp(prefix="zest-scratch-", dir=parent)
        return found

    def run(self, item: WorkItem) -> ResultEnvelope:
        started = time.time()
        t0 = time.perf_counter()
        saved_env = dict(os.environ)
        saved_cwd = os.getcwd()
        value = None
        error: ErrorInfo | None = None
        warnings: tuple = ()
        found: list[str] = []
        began: dict[str, _Before] | None = None
        scratch: dict[str, str] = {}
        try:
            with capture.Capture(item.log) as cap:
                try:
                    os.chdir(item.task.locator.directory or os.path.dirname(item.task.locator.zestfile))
                    base = os.getcwd()
                    began = self._begin(item)
                    scratch = self._scratch(item)
                    result = self._call(item, scratch)
                    try:
                        value = dump_result(result, base, found)
                    except Exception as e:  # noqa: BLE001 -- any pickling failure is reported
                        name = item.task.locator.name
                        error = ErrorInfo(
                            "PicklingError",
                            f"the return value of `{name}` can't be pickled: {e}. "
                            "Return values must be picklable, because they may be cached or passed between processes",
                            "",
                            True,
                        )
                    if error is None:
                        error = self._missing_creates(item)
                except TaskFailed as e:
                    error = ErrorInfo("TaskFailed", str(e), "", True)
                except BaseException as e:  # noqa: BLE001 -- a task may fail with anything
                    error = ErrorInfo(type(e).__name__, str(e), _traceback(e), False)
                if began is not None:
                    try:
                        self._end(item, began, error is not None)
                    except OSError as e:
                        if error is None:
                            error = ErrorInfo("StateError", f"can't record the outputs of the run: {e}", "", True)
                warnings = tuple(cap.warnings)
        finally:
            _restore(saved_env, saved_cwd)
            if error is None:
                for directory in scratch.values():
                    shutil.rmtree(directory, ignore_errors=True)
        if error is not None and scratch:
            kept = tuple(f"the `Scratch` directory `{name}` was kept at {path}" for name, path in scratch.items())
            error = error._replace(notes=(*error.notes, *kept))
        status = OK if error is None else FAILED
        return ResultEnvelope(
            run=item.run,
            status=status,
            value=value,
            paths=tuple(dict.fromkeys(found)),
            error=error,
            warnings=warnings,
            started=started,
            duration=time.perf_counter() - t0,
        )


def _rescue_warning(task: str, location: str, moved: list[restore.Rescued]) -> str:
    """The warning for files that emptying `location` moved out of the way."""
    shown = ", ".join(f"`{os.path.relpath(m.original, location)}`" for m in moved[:3])
    if len(moved) > 3:
        shown += f" and {len(moved) - 3} more"
    destination = os.path.dirname(moved[0].moved_to) if len(moved) == 1 else _common(moved)
    return (
        f"`{task}` emptied `{location}`, which held {len(moved)} file{'s' if len(moved) != 1 else ''} that Zest "
        f"didn't write ({shown}). They were moved to `{destination}` and are deleted after a week"
    )


def _common(moved: list[restore.Rescued]) -> str:
    return os.path.commonpath([os.path.dirname(m.moved_to) for m in moved])


def dump_result(result: object, base: str, found: list[str] | None = None) -> bytes:
    """The pickled form of a task's or source's return value. A relative `Path` in it is made absolute and
    normalised against `base`, the directory the code ran in, so that it names the same file wherever it is
    read. A `PurePath` is left as it is. Each `Path` in the value is appended to `found`, as an absolute path."""
    import io
    import pathlib

    class Pickler(pickle.Pickler):
        def reducer_override(self, obj):
            if isinstance(obj, pathlib.Path):
                absolute = os.path.normpath(os.path.join(base, obj))
                if found is not None:
                    found.append(absolute)
                if not obj.is_absolute():
                    return type(obj), (absolute,)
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
