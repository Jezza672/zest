"""The job runtime, shared by `_worker` and `_job` (wiki Architecture §7).

A work item runs by setting the working directory, capturing output into the log, calling the task, hashing
what it wrote, checking that what it read stayed the same, storing its entry and reporting the result.
The methods follow wiki Architecture §7, *Job runtime*, steps 1 to 5.
"""

import io
import os
import pickle
import shutil
import tempfile
import time
import traceback
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from zest.core import ir, keys
from zest.exec import capture
from zest.exec.protocol import UNMATCHED_LOCAL, ErrorInfo, ResultEnvelope, Status, WorkItem
from zest.frontend import loader, points, types, values, walk
from zest.frontend.declarations import TaskDecl, TaskFailed
from zest.state import entries, hashing, history, logs, manifests, restore
from zest.state import layout as state_layout
from zest.state.fileindex import FileIndex

_Before = tuple[dict[str, manifests.FileStat], manifests.Manifest | None]
"""What a `@creates` location held before a task: its files and its manifest."""


class Runtime:
    """Runs work items one at a time, keeping the Zestfiles it has loaded by their source digest."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.layout = state_layout.Layout(root)
        self.index = FileIndex(self.layout)
        self._loaded: dict[str, loader.LoadedZestfile] = {}

    def close(self) -> None:
        """Write what the file index learned, merging it with what other processes wrote."""
        try:
            self.index.save()
        except OSError:
            # The index only saves hashing on the next invocation. A `.zest/` that can't be written (read-only
            # or full filesystem) loses that and nothing else.
            pass

    def _locate(self, item: WorkItem) -> tuple[loader.LoadedZestfile, TaskDecl]:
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

    def _task_decl(self, item: WorkItem) -> TaskDecl:
        return self._locate(item)[1]

    def _task(self, item: WorkItem) -> Callable[..., object]:
        return self._task_decl(item).fn

    def _call(self, item: WorkItem, scratch: dict[str, str]) -> object:
        """Call the task with the values the invoker converted and the results of its dependencies.

        `inputs` maps a parameter to ("one", result) for a single dependency result, or to
        ("many", fields, ((point, result), ...)) for a fan-out, whose mapping is made here so that its
        keys are the named tuples of `frontend.points`. A result is None when the dependency returned
        nothing that was kept, and is otherwise pickled.
        """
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
        """Replace the manifests of the item's output locations with "being written", and empty each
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
                capture.warn(restore.rescue_warning(item.task.locator.name, location, moved))
        return before

    def _missing_creates(self, item: WorkItem) -> ErrorInfo | None:
        """The error for the first `@creates` path that doesn't exist after the task, or None."""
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

    def _end(
        self, item: WorkItem, before: dict[str, _Before], failed: bool, entry: str | None, outputs: _Outputs | None
    ) -> None:
        """Replace the manifests of the item's output locations with ones that list what is there and
        name `entry`, the entry the run stored, if any.

        When the task failed, a `@creates` location lists only what is new or different since the run started, and what
        the old manifest accounts for, because the task may not have written anything there and the other files
        that were there aren't Zest's."""
        outs, creates = self._locations(item)
        values = dict(item.keyed)
        known = {
            f.source: (f.seen, f.digest)
            for location in (outputs.locations if outputs is not None else ())
            for f in location.files
            if f.seen is not None and f.digest is not None
        }
        for location in outs:
            manifests.finish(
                self.layout,
                location,
                item.run,
                values.get(location, ()),
                entry=entry,
                known=known,
                local=item.local,
            )
        for location in creates:
            held, old = before[location] if failed else (None, None)
            manifests.finish(
                self.layout,
                location,
                item.run,
                values.get(location, ()),
                entry=entry,
                before=held,
                old=old,
                known=known,
            )

    def _scratch(self, item: WorkItem) -> dict[str, str]:
        """A fresh, empty directory for each `Scratch` parameter, in `scratch-dir` or the temp directory."""
        found: dict[str, str] = {}
        parent = item.scratch_dir
        if parent is not None:
            os.makedirs(parent, exist_ok=True)
        for name in item.scratch:
            found[name] = tempfile.mkdtemp(prefix="zest-scratch-", dir=parent)
        return found

    def _hash_outputs(self, item: WorkItem, decl: TaskDecl) -> _Outputs:
        """The digest of everything the run wrote, and what an entry needs to hold it.

        Each output file is hashed through the file index, and a task with a fingerprint function has it called
        once for each file, which records the fingerprint digest next to the raw one.

        Args:
            item: The run.
            decl: The run's task declaration, which holds its fingerprint function.

        Returns:
            The digest, the locations with their files, and the file index's records for the files.
        """
        outs, creates = self._locations(item)
        fingerprint = decl.fingerprint if item.fingerprint else None
        h = []
        locations = []
        paths: list[str] = []
        for number, location in enumerate((*outs, *creates)):
            kept = item.local if location in outs else ()
            stats = manifests.scan(location)
            files = []
            for rel in sorted(stats):
                info = stats[rel]
                path = location if not rel else os.path.join(location, rel)
                digest = None
                fp = None
                seen = None
                if info.kind == entries.FileKind.FILE:
                    seen = hashing.stat_key(os.stat(path))
                    raw = self.index.raw_digest(path, seen)
                    digest = raw
                    if fingerprint is not None:
                        fp = hashing.digest_bytes(_fingerprint_bytes(fingerprint(Path(path))))
                        self.index.record(path, seen, raw, fp)
                    paths.append(path)
                files.append(
                    entries.OutFile(
                        rel,
                        info.kind,
                        info.mode,
                        info.size,
                        digest,
                        fp,
                        path if info.kind == entries.FileKind.FILE else "",
                        info.target,
                        seen,
                        info.kind == entries.FileKind.FILE and bool(rel) and entries.is_local(rel, kept),
                    )
                )
                h.append(
                    hashing.frame(
                        str(number).encode(), rel.encode(), info.kind.encode(), fp or digest or info.target.encode()
                    )
                )
            locations.append(entries.OutLocation(location, tuple(files)))
        unmatched = _unmatched_local(item.local, locations, outs)
        if unmatched:
            capture.warn(_unmatched_local_warning(item.task.locator.name, unmatched))
        return _Outputs(keys.combine(h), tuple(locations), self.index.export(paths))

    def _changed(self, item: WorkItem) -> list[str]:
        """What the run read that changed while it ran (J23): input files whose stat differs from when they were
        hashed, directories that list other files, and the output locations of its direct dependencies whose
        manifest or files changed. What the run writes itself is left out."""
        skip = set(item.skip)
        found: list[str] = []
        for path, then in item.watch_files:
            if _inside(path, skip):
                continue
            try:
                now = hashing.stat_key(os.stat(path))
            except FileNotFoundError, NotADirectoryError:
                now = None  # a file that is gone differs from the stat it had
            if now != (tuple(then) if then is not None else None):
                found.append(path)
        for path, listing in item.watch_dirs:
            try:
                now = tuple((f.rel, f.stat) for f in hashing.walk_tree(path, skip))
            except FileNotFoundError, NotADirectoryError:
                now = None  # a directory that is gone, or that a run replaced by a file, differs from its listing
            if now != tuple((rel, tuple(st)) for rel, st in listing):
                found.append(path)
        for location, identity in item.watch_locations:
            manifest = manifests.read(self.layout, location)
            if manifest is None or manifest.identity != identity or not manifests.matches(location, manifest):
                found.append(location)
        return found

    def run(self, item: WorkItem) -> ResultEnvelope:
        started = time.time()
        t0 = time.perf_counter()
        saved_env = dict(os.environ)
        saved_cwd = os.getcwd()
        value = None
        error: ErrorInfo | None = None
        warnings: list[str] = []
        found: list[str] = []
        began: dict[str, _Before] | None = None
        scratch: dict[str, str] = {}
        digest: bytes | None = None
        outputs: _Outputs | None = None
        changed: list[str] = []
        try:
            with capture.Capture(item.log) as cap:
                try:
                    os.chdir(item.task.locator.directory or os.path.dirname(item.task.locator.zestfile))
                    base = os.getcwd()
                    decl = self._task_decl(item)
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
                    if error is None:
                        outputs = self._hash_outputs(item, decl)
                        digest = keys.result_digest(_value_digest(result, base, value, item), outputs.digest)
                        if item.cached:
                            changed = self._changed(item)
                            if changed:
                                capture.warn(_changed_warning(item.task.locator.name, changed))
                except TaskFailed as e:
                    error = ErrorInfo("TaskFailed", str(e), "", True)
                except BaseException as e:  # noqa: BLE001 -- a task may fail with anything
                    error = ErrorInfo(type(e).__name__, str(e), _traceback(e), False)
                warnings.extend(cap.warnings)
        finally:
            _restore(saved_env, saved_cwd)
            if error is None:
                for directory in scratch.values():
                    shutil.rmtree(directory, ignore_errors=True)
        duration = time.perf_counter() - t0
        stored: entries.Stored | None = None
        entry_name = None
        log = _store_log(self.layout, item) if item.assignment else None
        if error is None and item.cached and item.key and not changed and digest is not None and outputs is not None:
            try:
                stored = self._store(item, digest, value, found, outputs, log, started, duration)
            except entries.SourceChanged as e:
                warnings.append(_late(item, _wrote_warning(item.task.locator.name, e.path)))
                if item.assignment:
                    log = _store_log(self.layout, item)
            except OSError as e:
                warnings.append(
                    _late(item, f"`{item.task.locator.name}`'s result couldn't be stored: {e.strerror or e}")
                )
                if item.assignment:
                    log = _store_log(self.layout, item)  # the stored log holds the warning too
            if stored is not None and stored.published:
                entry_name = entries.entry_id(ir.task_id(item.task.full_path), item.key)
        if began is not None:
            try:
                self._end(item, began, error is not None, entry_name, outputs)
            except OSError as e:
                if error is None:
                    error = ErrorInfo("StateError", f"can't record the outputs of the run: {e}", "", True)
        if item.assignment:
            self._record(item, error is None, started, duration, log, entry_name)
        if error is not None and scratch:
            kept = tuple(f"the `Scratch` directory `{name}` was kept at {path}" for name, path in scratch.items())
            error = error._replace(notes=(*error.notes, *kept))
        status = Status.OK if error is None else Status.FAILED
        return ResultEnvelope(
            run=item.run,
            status=status,
            value=value,
            result_digest=digest,
            paths=tuple(dict.fromkeys(found)),
            outputs=outputs.records if outputs is not None else None,
            stored=stored is not None and stored.published,
            entry=entry_name,
            size=stored.size if stored is not None and stored.published else 0,
            error=error,
            warnings=tuple(warnings),
            started=started,
            duration=duration,
        )

    def _store(
        self,
        item: WorkItem,
        digest: bytes,
        value: bytes | None,
        found: list[str],
        outputs: _Outputs,
        log: str | None,
        started: float,
        duration: float,
    ) -> entries.Stored:
        new = entries.NewEntry(
            item.task.full_path,
            ir.task_id(item.task.full_path),
            item.key,
            item.keyed,
            digest,
            duration,
            started,
            log,
            tuple(item.listings),
            value,
            tuple(dict.fromkeys(found)),
            dict(item.components),
            outputs.locations,
        )
        return entries.store(self.layout, new, replace=item.replace)

    def _record(
        self, item: WorkItem, ok: bool, started: float, duration: float, log: str | None, entry: str | None
    ) -> None:
        """The run record that history keeps for the run's parameter assignment."""
        try:
            history.write(
                self.layout,
                history.RunRecord(
                    item.task.full_path,
                    ir.task_id(item.task.full_path),
                    item.assignment,
                    tuple(item.values_text),
                    history.Outcome.OK if ok else history.Outcome.FAILED,
                    started,
                    duration,
                    item.key or None,
                    {n: v.hex() for n, v in item.components} if item.components else None,
                    log,
                    entry,
                    tuple(item.listings),
                    tuple(item.snapshots),
                ),
            )
        except OSError:
            # History is for `zest log` and `--why`. A record that can't be written (full disk, `.zest/`
            # removed during the run) is lost, and the run's own result stands.
            pass


class _Outputs(NamedTuple):
    """What a run wrote: the digest of its output files, where to read them for an entry, and the file-index
    records made while hashing them."""

    digest: bytes
    locations: tuple[entries.OutLocation, ...]
    records: dict


def _fingerprint_bytes(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    raise TypeError(f"a fingerprint function returns bytes, not {type(value).__name__}")


def _value_digest(result: object, base: str, pickled: bytes | None, item: WorkItem) -> bytes:
    """The digest of a return value by the canonical walk (J21). A value nested too deeply for the walk is
    known by the digest of its pickle, with a warning."""
    try:
        return walk.walk(result, base).digest
    except RecursionError:
        capture.warn(
            f"the return value of `{item.task.locator.name}` is nested too deeply to compare by its content, "
            "so it is compared by its pickle, which can differ between runs that return equal values"
        )
        return hashing.digest_bytes(pickled or b"")


def _inside(path: str, paths: Collection[str]) -> bool:
    """Whether `path` is one of `paths` or below one."""
    return any(path == p or path.startswith(p + os.sep) for p in paths)


def _unmatched_local(
    patterns: Sequence[str], locations: Sequence[entries.OutLocation], outs: Sequence[str]
) -> list[str]:
    """The `local=` patterns that match no file in the `Out` directories `outs` among `locations`."""
    if not patterns:
        return []
    rels = [
        f.rel for loc in locations if loc.path in outs for f in loc.files if f.kind == entries.FileKind.FILE and f.rel
    ]
    return [pattern for pattern in patterns if not any(entries.is_local(rel, [pattern]) for rel in rels)]


def _unmatched_local_warning(task: str, patterns: list[str]) -> str:
    shown = ", ".join(f"`{p}`" for p in patterns)
    return (
        f"`{task}{UNMATCHED_LOCAL}{'s' if len(patterns) > 1 else ''} {shown} that match"
        f"{'' if len(patterns) > 1 else 'es'} no file in its `Out` directories, so nothing is kept out of the "
        "cache for it. Patterns start at the output directory, as in `waves/**`"
    )


def _changed_warning(task: str, changed: list[str]) -> str:
    shown = ", ".join(f"`{p}`" for p in changed[:3])
    if len(changed) > 3:
        shown += f" and {len(changed) - 3} more"
    return (
        f"`{task}` read {shown}, which changed while it ran, so its result isn't stored. "
        "Run it again once nothing is editing its inputs"
    )


def _wrote_warning(task: str, path: str) -> str:
    return (
        f"`{task}` wrote `{path}`, which changed while it ran, so its result isn't stored. "
        "Run it again once nothing else is writing its outputs"
    )


def _late(item: WorkItem, text: str) -> str:
    """Add a warning to the run's live log after capture has ended, and return it."""
    writer = logs.LogWriter(item.log)
    try:
        writer.write(logs.LogKind.WARNING, text.encode())
    finally:
        writer.close()
    return text


def _store_log(layout: state_layout.Layout, item: WorkItem) -> str | None:
    """Keep the finished log of the run, once, under an id that the entry and the history record share."""
    log_id = f"{item.invocation}-{item.run}"
    try:
        return log_id if logs.store(layout, item.log, log_id) else None
    except OSError:
        # The log is kept for `zest log`. When it can't be stored (full disk), the run has no stored log.
        return None


def dump_result(result: object, base: str, found: list[str] | None = None) -> bytes:
    """The pickled form of a task's or source's return value. A relative `Path` in it is made absolute and
    normalised against `base`, the directory the code ran in, so that it names the same file wherever it is
    read. A `PurePath` is left as it is. Each `Path` in the value is appended to `found`, as an absolute path."""

    class Pickler(pickle.Pickler):
        def reducer_override(self, obj: Any) -> Any:  # noqa: ANN401 -- the signature of `pickle.Pickler`
            if isinstance(obj, Path):
                absolute = os.path.normpath(os.path.join(base, obj))
                if found is not None:
                    found.append(absolute)
                if not obj.is_absolute():
                    return type(obj), (absolute,)
            return NotImplemented

    buffer = io.BytesIO()
    Pickler(buffer).dump(result)
    return buffer.getvalue()


def _unpickle(data: bytes | None) -> object:
    return None if data is None else pickle.loads(data)


def _traceback(error: BaseException) -> str:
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
        # A task can remove its working directory or make it unreachable. The next task changes to its own
        # directory before it runs, so staying where we are is harmless.
        pass
