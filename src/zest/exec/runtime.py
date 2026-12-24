"""The job runtime, shared by `_worker` and `_job` (wiki Architecture §7).

A work item runs by setting the working directory, capturing output into the log, calling the task, hashing
what it wrote, checking that what it read stayed the same, storing its entry and reporting the result.
The methods follow wiki Architecture §7, *Job runtime*, steps 1 to 5.
"""

import contextlib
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
from zest.exec import capture, procs
from zest.exec.protocol import UNMATCHED_LOCAL, ErrorInfo, ResultEnvelope, Status, WorkItem
from zest.frontend import globbing, loader, points, types, values, walk
from zest.frontend.declarations import TaskDecl, TaskFailed, use_output_dir
from zest.state import claims, entries, hashing, history, live, logs, manifests, modifies, restore
from zest.state import layout as state_layout
from zest.state.fileindex import FileIndex

_Before = tuple[dict[str, manifests.FileStat], manifests.Manifest | None]
"""What a `@creates` location held before a task: its files and its manifest."""


class _Modified(NamedTuple):
    """The state of the files a `@modifies` task changes before it runs."""

    state: modifies.Snapshot
    """The files and their digest."""
    charged: tuple[str, int] | None
    """The name and charged size of the entry stored for the state; None when none was stored."""


class _ClaimsLost(Exception):
    """A claim of the run was taken over before its task started."""


class Runtime:
    """Runs work items one at a time, keeping the Zestfiles it has loaded by their source digest."""

    def __init__(self, root: str) -> None:
        """Prepare a runtime for the project at `root`.

        Args:
            root: The project root.
        """
        self.root = root
        self.layout = state_layout.Layout(root)
        self.index = FileIndex(self.layout)
        self._loaded: dict[str, loader.LoadedZestfile] = {}
        self._window = procs.TaskWindow()

    def close(self) -> None:
        """Write what the file index learned, merging it with what other processes wrote."""
        try:
            self.index.save()
        except OSError:
            # The index only saves hashing on the next invocation. A `.zest/` that can't be written (read-only
            # or full filesystem) loses that and nothing else.
            pass

    def _locate(self, item: WorkItem) -> tuple[loader.LoadedZestfile, TaskDecl]:
        """Find the Zestfile and declaration of the task a work item runs.

        A Zestfile that hasn't been loaded yet is loaded from its stored source.

        Args:
            item: The work item.

        Returns:
            The loaded Zestfile and the task's declaration.

        Raises:
            LookupError: The item wasn't sent with the task's Zestfile, or the Zestfile has no such task.
        """
        locator = item.task.locator
        loaded = None
        sources = {}
        for snap in item.task.snapshots:
            if snap.digest not in self._loaded:
                sources[snap.digest] = state_layout.read_snapshot(self.layout, snap.digest)
                loader.pin_snapshot(self.root, snap.path, snap.digest, sources[snap.digest])
        for snap in item.task.snapshots:
            found = self._loaded.get(snap.digest)
            if found is None:
                found = loader.load_snapshot(self.root, snap.path, snap.digest, sources[snap.digest])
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
        """Find the declaration of the task a work item runs.

        Args:
            item: The work item.

        Returns:
            The declaration.

        Raises:
            LookupError: The task can't be found (see `_locate`).
        """
        return self._locate(item)[1]

    def _task(self, item: WorkItem) -> Callable[..., object]:
        """Find the function of the task a work item runs.

        Args:
            item: The work item.

        Returns:
            The task's function.

        Raises:
            LookupError: The task can't be found (see `_locate`).
        """
        return self._task_decl(item).fn

    def _call(self, item: WorkItem, scratch: dict[str, str]) -> object:
        """Call the task with the values the invoker converted and the results of its dependencies.

        `inputs` maps a parameter to ("one", result) for a single dependency result, or to
        ("many", fields, ((point, result), ...)) for a fan-out, whose mapping is made here so that its
        keys are the named tuples of `frontend.points`. A result is None when the dependency returned
        nothing that was kept, and is otherwise pickled.

        Args:
            item: The work item.
            scratch: The `Scratch` directory of each `Scratch` parameter, by parameter name.

        Returns:
            What the task returned.

        Raises:
            Exception: Whatever the task raises.
        """
        loaded, decl = self._locate(item)
        use_output_dir(item.output_dir)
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

    def _stop_left_behind(self, item: WorkItem) -> None:
        """Stop the processes a task left running after it returned, and warn about them.

        A run has ended only when every process it started has stopped (wiki Architecture §7, Job runtime). The
        processes are stopped before the outputs are hashed, so that they can't change them afterwards.

        Args:
            item: The work item whose task returned.
        """
        stopped = procs.stop_left_behind()
        if stopped:
            noun = "process" if stopped == 1 else "processes"
            capture.warn(
                f"`{item.task.locator.name}` left {stopped} {noun} running after it returned, so Zest stopped them"
            )

    def _locations(self, item: WorkItem) -> tuple[list[str], list[str]]:
        """Find the output locations of a work item.

        Args:
            item: The work item.

        Returns:
            The paths of its output directories and of its `@creates` paths, each path once.
        """
        outs = list(dict.fromkeys(path for _, path in item.outs))
        creates = list(dict.fromkeys(path for _, path in item.creates))
        return outs, creates

    def _begin(self, item: WorkItem) -> dict[str, _Before]:
        """Replace the manifests of the item's output locations with "being written", and empty each output directory.

        What the old manifest doesn't account for goes to `.zest/rescued/`, with a warning.

        Args:
            item: The work item.

        Returns:
            What each `@creates` location held before the task, by path, with its manifest. `_end` uses it to tell what
            the task wrote.
        """
        outs, creates = self._locations(item)
        values = dict(item.keyed)
        old = {location: manifests.read(self.layout, location) for location in (*outs, *creates)}
        before = {location: (manifests.scan(location), old[location]) for location in creates}
        for location in (*outs, *creates):
            manifests.begin(self.layout, location, item.run, item.task.full_path, values.get(location, ()))
        for location in outs:
            moved = restore.empty(self.layout, location, old[location])
            if moved:
                capture.warn(restore.rescue_warning(item.task.locator.name, location, moved))
        return before

    def _missing_creates(self, item: WorkItem) -> ErrorInfo | None:
        """Find the first `@creates` path that doesn't exist after the task.

        Args:
            item: The work item.

        Returns:
            The error for that path; None when every `@creates` path exists.
        """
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
        """Replace the manifests of the item's output locations with ones that list what is there.

        The manifests name `entry`, the entry the run stored, if any.

        When the task failed, a `@creates` location lists only what is new or different since the run started, and what
        the old manifest accounts for, because the task may not have written anything there and the other files
        that were there aren't Zest's.

        Args:
            item: The work item.
            before: What `_begin` returned.
            failed: Whether the run failed.
            entry: The name of the entry the run stored; None when it stored none.
            outputs: What the run wrote, whose digests save hashing the files again; None when the run didn't get as far
                as hashing its outputs.
        """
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
                item.task.full_path,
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
                item.task.full_path,
                values.get(location, ()),
                entry=entry,
                before=held,
                old=old,
                known=known,
            )

    def _scratch(self, item: WorkItem) -> dict[str, str]:
        """Make a fresh, empty directory for each `Scratch` parameter, in `scratch-dir` or the temp directory.

        Args:
            item: The work item.

        Returns:
            The directory of each `Scratch` parameter, by parameter name.
        """
        found: dict[str, str] = {}
        parent = item.scratch_dir
        if parent is not None:
            os.makedirs(parent, exist_ok=True)
        for name in item.scratch:
            found[name] = tempfile.mkdtemp(prefix="zest-scratch-", dir=parent)
        return found

    def _hash_outputs(self, item: WorkItem, decl: TaskDecl) -> _Outputs:
        """Hash everything the run wrote, and collect what an entry needs to hold it.

        Each output file is hashed through the file index, and a task with a fingerprint function has it called
        once for each file, which records the fingerprint digest next to the raw one. A warning is emitted for `local=`
        patterns that match no file.

        Args:
            item: The work item.
            decl: The task's declaration, which holds its fingerprint function.

        Returns:
            The digest of the outputs, the files of each location and the file-index records made.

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

    def _modified_before(self, item: WorkItem, started: float) -> _Modified | None:
        """Take the state of the files a `@modifies` task changes, and store them so they can be put back.

        The files are stored as the entry of their state (`modifies.state_key`), unless it exists already. A state
        that can't be stored is still recorded: it only costs the ability to restore it.

        Args:
            item: The work item.
            started: When the run started, as seconds since the epoch.

        Returns:
            The state, and the name and charged size of the entry stored for it, which is None when it was stored
            before or can't be stored. None for a task that doesn't declare `@modifies` or has no cache key.
        """
        if not (item.modifies and item.cached and item.key):
            return None
        state = modifies.snapshot(self.index, globbing.files_matching(item.modifies, item.modifies_base))
        task_id = ir.task_id(item.task.full_path)
        charged = None
        if not modifies.is_stored(self.layout, task_id, item.key, state.digest):
            key = modifies.state_key(item.key, state.digest)
            new = entries.NewEntry(
                task=item.task.full_path,
                task_id=task_id,
                key=key,
                values=(),
                result=bytes.fromhex(state.digest),
                duration=0.0,
                started=started,
                log=None,
                listings=(),
                value=None,
                paths=(),
                components={},
                outputs=modifies.locations(state),
            )
            try:
                stored = entries.store(self.layout, new)
                if stored.published:
                    charged = (entries.entry_id(task_id, key), stored.size)
            except OSError:
                pass  # the files can't be put back, which the decision handles; the change is still recorded
        return _Modified(state, charged)

    def _modified_after(self, item: WorkItem, before: modifies.Snapshot, outputs: _Outputs) -> modifies.Snapshot:
        """Take the state of the files a `@modifies` task changed, and warn when a forced rerun changed them again.

        Args:
            item: The work item.
            before: The state before the run.
            outputs: What the run wrote, which learns the digests of the files.

        Returns:
            The state of the files the task's patterns match now.
        """
        state = modifies.snapshot(self.index, globbing.files_matching(item.modifies, item.modifies_base))
        outputs.records.update(self.index.export([f.path for f in state.files]))
        if item.replace and state.digest != before.digest:
            task_id = ir.task_id(item.task.full_path)
            if any(r.after_digest == before.digest for r in modifies.read_records(self.layout, task_id, item.key)):
                capture.warn(
                    f"`{item.task.locator.name}` was run again on files that it had already changed, and changed "
                    "them again, so running it twice isn't the same as running it once. "
                    "Revert the files to their content from before the first run, then run the task without "
                    "`--rerun`: Zest applies the change once"
                )
        return state

    def _changed(self, item: WorkItem) -> list[str]:
        """Find what the run read that changed while it ran (J23).

        That is input files whose stat differs from when they were hashed, directories that list other files, and the
        output locations of its direct dependencies whose manifest or files changed. What the run writes itself is left
        out.

        Args:
            item: The work item, which holds what to watch.

        Returns:
            The paths that changed.
        """
        skip = set(item.skip)
        found: list[str] = []
        for path, then in item.watch_files:
            if _inside(path, skip):
                continue
            try:
                now = hashing.stat_key(os.stat(path))
            except OSError:
                now = None  # a file that is gone or can't be read differs from the stat it had
            if now != (tuple(then) if then is not None else None):
                found.append(path)
        for path, listing in item.watch_dirs:
            try:
                now = tuple((f.rel, f.stat) for f in hashing.walk_tree(path, skip))
            except OSError:
                now = None  # a directory that is gone, can't be read or was replaced by a file differs from its listing
            if now != tuple((rel, tuple(st)) for rel, st in listing):
                found.append(path)
        for location, identity in item.watch_locations:
            manifest = manifests.read(self.layout, location)
            if manifest is None or manifest.identity != identity or not manifests.matches(location, manifest):
                found.append(location)
        return found

    def run(self, item: WorkItem) -> ResultEnvelope:
        """Run one work item and return what it reported.

        Whatever the task does, including failing, is in the returned envelope. The claims the item carries are
        made this job's own first, kept alive while the item runs and given back after its entry is stored.

        Args:
            item: The work item to run.

        Returns:
            The result envelope of the run. Its status is `CANCELLED` when a claim was taken over, or a run the
            claims were taken over from may have written into the same place: nothing is stored then.
        """
        if not item.claims:
            return self._run(item, None)
        guard = claims.Guard(self.layout, item.claims, item.invocation, item.run)
        adopted = guard.adopt(self._stop_task)
        if adopted is None:
            return _discarded(item, time.time(), "its claims were taken over before it started")
        try:
            return self._run(item, guard)
        finally:
            adopted.release()
            procs.resume()  # the heartbeat has stopped, so nothing stops the next item's commands

    def _stop_task(self) -> None:
        """Stop the task that is running, on the thread of the heartbeat that found its claims taken over.

        The task's thread is interrupted, its commands are refused and the processes it started are stopped.
        """
        procs.refuse_commands()
        self._window.interrupt()
        procs.halt()

    def _run(self, item: WorkItem, guard: claims.Guard | None) -> ResultEnvelope:
        """Run one work item whose claims, if it has any, are the job's own.

        Args:
            item: The work item to run.
            guard: The item's claims; None for an item that holds none.

        Returns:
            The result envelope of the run.
        """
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
        before: modifies.Snapshot | None = None
        after: modifies.Snapshot | None = None
        snapshot: tuple[str, int] | None = None
        try:
            with capture.capture_for(item.log, item.interactive) as cap:
                try:
                    os.chdir(item.task.locator.directory or os.path.dirname(item.task.locator.zestfile))
                    base = os.getcwd()
                    decl = self._task_decl(item)
                    began = self._begin(item)
                    modified = self._modified_before(item, started)
                    before = None if modified is None else modified.state
                    snapshot = None if modified is None else modified.charged
                    scratch = self._scratch(item)
                    if guard is not None and not _holds(guard):
                        guard.lost = True
                        raise _ClaimsLost
                    with self._window.open():
                        try:
                            result = self._call(item, scratch)
                        finally:
                            with contextlib.suppress(
                                OSError
                            ):  # stopping is best effort; the task's own error matters more
                                self._stop_left_behind(item)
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
                        outputs_digest = outputs.digest
                        if before is not None:
                            after = self._modified_after(item, before, outputs)
                            outputs_digest = keys.combine([outputs_digest, bytes.fromhex(after.digest)])
                        digest = keys.result_digest(_value_digest(result, base, value, item), outputs_digest)
                        if item.cached:
                            changed = self._changed(item)
                            if changed:
                                capture.warn(_changed_warning(item.task.locator.name, changed))
                except _ClaimsLost:
                    pass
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
        reason = self._lost_reason(guard)
        if reason:
            return _discarded(item, started, reason, tuple(warnings), duration, snapshot)
        stored: entries.Stored | None = None
        entry_name = None
        log = _store_log(self.layout, item) if item.assignment else None
        # `after` is set only when `before` is; the second test lets the type checker see it
        entry_key = (
            item.key if after is None or before is None else modifies.run_key(item.key, before.digest, after.digest)
        )
        if error is None and item.cached and item.key and not changed and digest is not None and outputs is not None:
            try:
                stored = self._store(item, entry_key, after, digest, value, found, outputs, log, started, duration)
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
                entry_name = entries.entry_id(ir.task_id(item.task.full_path), entry_key)
        if error is None and before is not None and after is not None and digest is not None:
            try:
                modifies.record(self.layout, ir.task_id(item.task.full_path), item.key, before, after, digest)
            except OSError as e:
                warnings.append(
                    _late(
                        item,
                        f"`{item.task.locator.name}` changed its files, but Zest couldn't record that: "
                        f"{e.strerror or e}. It may apply the change again",
                    )
                )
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
            replaced=stored.replaced if stored is not None and stored.published else 0,
            snapshot=snapshot,
            error=error,
            warnings=tuple(warnings),
            started=started,
            duration=duration,
        )

    def _lost_reason(self, guard: claims.Guard | None) -> str:
        """Find out whether a run may be stored.

        It may when its job wasn't stopped, its claims are still its own and no earlier holder wrote beside it.

        A run that took over a claim from a dead holder reads that holder's heartbeat: if it moved, the holder may
        have written into the same place, so the run's result can't be trusted. The run then waits for that holder
        to stop, so that deciding the run again doesn't start it beside the holder.

        Args:
            guard: The run's claims; None for a run that holds none.

        Returns:
            Why the result has to be discarded; empty when the run's claims are its own and nothing else wrote.
        """
        if procs.halted():
            return "the job was stopped"
        if guard is None:
            return ""
        if guard.lost or not _holds(guard):
            return "its claims were taken over while it ran"
        if guard.previous_moved():
            observer = live.Observer(self.layout)
            while not guard.previous_stopped(observer):
                time.sleep(0.1)
            return "the run it took its claims over from may have written to the same place"
        return ""

    def _store(
        self,
        item: WorkItem,
        entry_key: str,
        files: modifies.Snapshot | None,
        digest: bytes,
        value: bytes | None,
        found: list[str],
        outputs: _Outputs,
        log: str | None,
        started: float,
        duration: float,
    ) -> entries.Stored:
        """Store the run's entry in the cache.

        Args:
            item: The work item.
            entry_key: The hex key to store the entry under: the run's key, or for a `@modifies` task the key of
                the run's entry (`modifies.run_key`).
            files: The `@modifies` files as the run left them; None for a task that doesn't declare `@modifies`.
            digest: The run's result digest.
            value: The pickled return value.
            found: The paths in the return value.
            outputs: What the run wrote.
            log: The id of the stored log; None when there is none.
            started: When the run started, as seconds since the epoch.
            duration: How long the run took, in seconds.

        Returns:
            Whether this call published the entry, and the entry's size.

        Raises:
            SourceChanged: An output file changed after it was hashed.
            OSError: The entry can't be written.
        """
        new = entries.NewEntry(
            task=item.task.full_path,
            task_id=ir.task_id(item.task.full_path),
            key=entry_key,
            values=item.keyed,
            result=digest,
            duration=duration,
            started=started,
            log=log,
            listings=tuple(item.listings),
            value=value,
            paths=tuple(dict.fromkeys(found)),
            components=dict(item.components),
            outputs=outputs.locations if files is None else (*outputs.locations, *modifies.locations(files)),
        )
        return entries.store(self.layout, new, replace=item.replace)

    def _record(
        self, item: WorkItem, ok: bool, started: float, duration: float, log: str | None, entry: str | None
    ) -> None:
        """Write the run record that history keeps for the run's parameter assignment.

        Args:
            item: The work item.
            ok: Whether the run succeeded.
            started: When the run started, as seconds since the epoch.
            duration: How long the run took, in seconds.
            log: The id of the stored log; None when there is none.
            entry: The name of the stored entry; None when none was stored.
        """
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
    """What a run wrote.

    It holds the digest of its output files, where to read them for an entry, and the file-index records made while
    hashing them.
    """

    digest: bytes
    locations: tuple[entries.OutLocation, ...]
    records: dict


def _holds(guard: claims.Guard) -> bool:
    """Say whether a run still holds all its claims.

    Args:
        guard: The run's claims.

    Returns:
        True when they all name the run. False when one was taken over, and also when a claim can't be read, because
        the run then isn't known to hold it.
    """
    try:
        return guard.check()
    except OSError:
        return False


def _discarded(
    item: WorkItem,
    started: float,
    reason: str,
    warnings: tuple = (),
    duration: float = 0.0,
    snapshot: tuple[str, int] | None = None,
) -> ResultEnvelope:
    """Make the envelope of a run that stopped without storing anything, because its claims can't be trusted.

    Args:
        item: The work item.
        started: When the run started, as seconds since the epoch.
        reason: Why the run stopped, which completes "`task` stopped because ...".
        warnings: The warnings the run emitted.
        duration: How long the run took, in seconds.
        snapshot: The name and charged size of the `@modifies` state entry the run stored before it started.

    Returns:
        A `CANCELLED` envelope.
    """
    name = item.task.locator.name
    error = ErrorInfo("ClaimLost", f"`{name}` stopped because {reason}; zest decides it again", "", True)
    return ResultEnvelope(
        run=item.run,
        status=Status.CANCELLED,
        error=error,
        warnings=warnings,
        started=started,
        duration=duration,
        snapshot=snapshot,
    )


def _fingerprint_bytes(value: object) -> bytes:
    """Turn the value a fingerprint function returned into bytes.

    Args:
        value: What the fingerprint function returned.

    Returns:
        The value itself when it is bytes, or its UTF-8 encoding when it is a string.

    Raises:
        TypeError: The value is neither bytes nor a string.
    """
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    raise TypeError(f"a fingerprint function returns bytes, not {type(value).__name__}")


def _value_digest(result: object, base: str, pickled: bytes | None, item: WorkItem) -> bytes:
    """Compute the digest of a return value by the canonical walk (J21).

    A value nested too deeply for the walk is known by the digest of its pickle, with a warning.

    Args:
        result: The task's return value.
        base: The directory the task ran in, which relative paths in the value are taken from.
        pickled: The pickled value, used when the walk is too deep; None when there is none.
        item: The work item, which names the task in the warning.

    Returns:
        The digest.
    """
    try:
        return walk.walk(result, base).digest
    except RecursionError:
        capture.warn(
            f"the return value of `{item.task.locator.name}` is nested too deeply to compare by its content, "
            "so it is compared by its pickle, which can differ between runs that return equal values"
        )
        return hashing.digest_bytes(pickled or b"")


def _inside(path: str, paths: Collection[str]) -> bool:
    """Say whether a path is one of some paths or below one.

    Args:
        path: The path to test.
        paths: The paths to compare it with.

    Returns:
        True when `path` equals one of `paths` or is below one.
    """
    return any(path == p or path.startswith(p + os.sep) for p in paths)


def _unmatched_local(
    patterns: Sequence[str], locations: Sequence[entries.OutLocation], outs: Sequence[str]
) -> list[str]:
    """Find the `local=` patterns that match no file in the `Out` directories.

    Args:
        patterns: The `@cached(local=...)` patterns of the run.
        locations: The files that each output location holds after the run.
        outs: The paths of the `Out` directories among `locations`.

    Returns:
        The patterns that match none of the files in those directories.
    """
    if not patterns:
        return []
    rels = [
        f.rel for loc in locations if loc.path in outs for f in loc.files if f.kind == entries.FileKind.FILE and f.rel
    ]
    return [pattern for pattern in patterns if not any(entries.is_local(rel, [pattern]) for rel in rels)]


def _unmatched_local_warning(task: str, patterns: list[str]) -> str:
    """Word the warning for `local=` patterns that match no file.

    Args:
        task: The task's name.
        patterns: The patterns that match nothing.

    Returns:
        The warning, which starts with the task's name followed by `UNMATCHED_LOCAL`.
    """
    shown = ", ".join(f"`{p}`" for p in patterns)
    return (
        f"`{task}{UNMATCHED_LOCAL}{'s' if len(patterns) > 1 else ''} {shown} that match"
        f"{'' if len(patterns) > 1 else 'es'} no file in its `Out` directories, so nothing is kept out of the "
        "cache for it. Patterns start at the output directory, as in `waves/**`"
    )


def _changed_warning(task: str, changed: list[str]) -> str:
    """Word the warning for inputs that changed while the run read them.

    Args:
        task: The task's name.
        changed: The paths that changed.

    Returns:
        The warning. It names up to three paths and says how many more there were.
    """
    shown = ", ".join(f"`{p}`" for p in changed[:3])
    if len(changed) > 3:
        shown += f" and {len(changed) - 3} more"
    return (
        f"`{task}` read {shown}, which changed while it ran, so its result isn't stored. "
        "Run it again once nothing is editing its inputs"
    )


def _wrote_warning(task: str, path: str) -> str:
    """Word the warning for an output that changed while the run's entry was being stored.

    Args:
        task: The task's name.
        path: The path that changed.

    Returns:
        The warning.
    """
    return (
        f"`{task}` wrote `{path}`, which changed while it ran, so its result isn't stored. "
        "Run it again once nothing else is writing its outputs"
    )


def _late(item: WorkItem, text: str) -> str:
    """Add a warning to the run's live log after capture has ended.

    Args:
        item: The work item, which names the log.
        text: The warning.

    Returns:
        `text`, so a caller can add it to the envelope.
    """
    writer = logs.LogWriter(item.log)
    try:
        writer.write(logs.LogKind.WARNING, text.encode())
    finally:
        writer.close()
    return text


def _store_log(layout: state_layout.Layout, item: WorkItem) -> str | None:
    """Keep the finished log of the run, once, under an id that the entry and the history record share.

    Args:
        layout: The project's `.zest/`.
        item: The work item, which names the live log, the invocation and the run.

    Returns:
        The id the log is stored under; None when the log couldn't be stored.
    """
    log_id = f"{item.invocation}-{item.run}"
    try:
        return log_id if logs.store(layout, item.log, log_id) else None
    except OSError:
        # The log is kept for `zest log`. When it can't be stored (full disk), the run has no stored log.
        return None


def dump_result(result: object, base: str, found: list[str] | None = None) -> bytes:
    """Pickle a task's or source's return value.

    A relative `Path` in it is made absolute and normalised against `base`, the directory the code ran in, so
    that it names the same file wherever it is read. A `PurePath` is left as it is.

    Args:
        result: The return value.
        base: The directory the code ran in.
        found: A list that each `Path` in the value is appended to, as an absolute path.

    Returns:
        The pickled value.

    Raises:
        Exception: The value can't be pickled. This is whatever `pickle` raises for it.
    """

    class Pickler(pickle.Pickler):
        def reducer_override(self, obj: Any) -> Any:  # noqa: ANN401 -- the signature of `pickle.Pickler`
            """Pickle a relative `Path` as an absolute one, and note every `Path`.

            Args:
                obj: The object being pickled.

            Returns:
                A reduction for a relative `Path`; `NotImplemented` for everything else, which `pickle` handles.
            """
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
    """Unpickle a result that a dependency passed on.

    Args:
        data: The pickled value, or None when the dependency kept none.

    Returns:
        The value, or None when `data` is None.
    """
    return None if data is None else pickle.loads(data)


def _traceback(error: BaseException) -> str:
    # Zest's own frames (the runtime calling the task, or a task called as a function) aren't the task's
    """Format an exception's traceback without Zest's own frames.

    The frames of the runtime that called the task, and of a task called as a function, aren't the task's own, so they
    are left out, in the chained exceptions too.

    Args:
        error: The exception the task raised.

    Returns:
        The formatted traceback, without a trailing newline.
    """
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep

    def trim(exception: traceback.TracebackException) -> None:
        """Remove Zest's frames from an exception and the exceptions chained to it.

        Args:
            exception: The exception to trim in place.
        """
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
    """Put the environment and the working directory back as they were before the task.

    Args:
        env: The environment variables from before the task.
        cwd: The working directory from before the task. A directory that can't be entered is ignored.
    """
    if dict(os.environ) != env:
        os.environ.clear()
        os.environ.update(env)
    try:
        os.chdir(cwd)
    except OSError:
        # A task can remove its working directory or make it unreachable. The next task changes to its own
        # directory before it runs, so staying where we are is harmless.
        pass
