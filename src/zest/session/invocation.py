"""One invocation: lifecycle steps 2 to 9, wiring the layers below together (architecture.md §1)."""

import os
from typing import TYPE_CHECKING

from zest.core.errors import UsageError
from zest.core.ir import TaskSpec

if TYPE_CHECKING:
    from zest.exec.executors.local import LocalExecutor
    from zest.frontend.loader import LoadedZestfile
    from zest.state.layout import Layout

# Flags that the command goes past step 4 for: a command that names tasks and asks for nothing else.
_STOPS_AT_LOADING = ("help", "list", "version")


class Invocation:
    def __init__(self, args, console):
        self.args = args
        self.console = console
        self.cwd = os.getcwd()
        self.zestfile: str | None = (
            None  # the nearest Zestfile, for tasks given without a path
        )
        self.root: str | None = None
        self.layout: Layout | None = None
        self.id: str | None = None
        self.executor: LocalExecutor | None = None
        self._live: str | None = None
        self._loaded: dict[str, LoadedZestfile] = {}  # Zestfile path -> its loaded form
        self._specs: dict[str, dict[str, TaskSpec]] = {}
        self._failed = False

    # step 2
    def locate(self) -> None:
        from zest.frontend import locate

        self.zestfile = locate.nearest_zestfile(self.cwd)
        first = None
        for path, _ in self.args.tasks:
            if path is not None:
                first = locate.zestfile_at(path, self.cwd)
                break
        first = first or self.zestfile
        if first is None:
            raise UsageError(
                f"no Zestfile.py in {self.cwd} or any directory above it\n"
                "create a Zestfile.py, or name one with `zest path/to/dir:task`"
            )
        self.root = locate.project_root(first)

    def will_execute(self) -> bool:
        """Whether the command goes past step 4: it names tasks and no flag stops at loading."""
        return bool(self.args.tasks) and not any(
            self.args.flag(f) for f in _STOPS_AT_LOADING
        )

    def start(self) -> None:
        """Create `.zest/` and start the first worker, so its start-up overlaps loading."""
        from zest.exec import procs
        from zest.exec.executors.local import LocalExecutor
        from zest.state import layout, live

        assert self.root is not None, "locate() runs before start()"
        self.layout = layout.ensure(self.root)
        self.id = layout.new_invocation_id()
        self._live = live.register(self.layout, self.id)
        os.makedirs(self.layout.run_dir(self.id), exist_ok=True)
        procs.subreap()
        self.executor = LocalExecutor(self.layout, self.id, self.root)
        self.executor.prestart()

    # step 3
    def load(self) -> None:
        from zest.frontend import loader, locate, lower

        assert self.root is not None, "locate() runs before load()"
        paths = []
        if self.zestfile is not None:
            paths.append(self.zestfile)
        for path, _ in self.args.tasks:
            if path is not None:
                paths.append(locate.zestfile_at(path, self.cwd))
        for path in paths:
            if path in self._loaded:
                continue
            loaded = loader.load(self.root, path)
            self._loaded[path] = loaded
            self._specs[path] = lower.lower(loaded)

    def default_specs(self) -> dict[str, TaskSpec]:
        return self._specs.get(self.zestfile, {}) if self.zestfile else {}

    def _resolve(self, path: str | None, name: str) -> TaskSpec:
        from zest.frontend import locate

        zestfile = (
            locate.zestfile_at(path, self.cwd) if path is not None else self.zestfile
        )
        specs = self._specs.get(zestfile, {})
        if name in specs:
            return specs[name]
        raise UsageError(_unknown_task(name, specs))

    def specs_for(self, tasks) -> list[TaskSpec]:
        return [self._resolve(path, name) for path, name in tasks]

    # steps 5 to 8
    def execute(self) -> int:
        from zest.core.errors import RunFailed
        from zest.exec import protocol
        from zest.exec.executors.local import failed_envelope
        from zest.exec.follow import Follower

        if self.args.values:
            key = self.args.values[0][0]
            raise UsageError(f"nothing in this invocation takes `{key}`")
        if self.args.passthrough:
            raise UsageError("nothing in this invocation takes arguments after `--`")
        assert self.executor is not None, "start() runs before execute()"
        wanted: list[tuple[str, TaskSpec]] = []
        for (path, name), spec in zip(
            self.args.tasks, self.specs_for(self.args.tasks), strict=True
        ):
            if all(spec != seen for _, seen in wanted):
                wanted.append((f"{path}:{name}" if path is not None else name, spec))

        keep_going = bool(self.args.flag("keep_going"))
        for typed, spec in wanted:
            item = self._item(spec)
            self.executor.start(item, {})
            follower = Follower(item.log)
            envelope = None
            while envelope is None:
                ends = self.executor.poll(0.05)
                for record in follower.poll():
                    self.console.record(record)
                for end in ends:
                    envelope = end.envelope or failed_envelope(
                        item, _died(end.status, end.detail)
                    )
            for record in follower.poll():
                self.console.record(record)
            if envelope.status != protocol.OK:
                self._failed = True
                self.console.failure(spec.name, envelope.error, self._rerun(typed))
                if not keep_going:
                    break
        return RunFailed.exit_code if self._failed else 0

    def _rerun(self, typed: str) -> str:
        """The command that runs the task again: the task as it was typed, and the -C directory if given."""
        import shlex

        directory = self.args.flag("directory")
        prefix = f"-C {shlex.quote(directory)} " if directory else ""
        return f"zest {prefix}{shlex.quote(typed)}"

    def _item(self, spec: TaskSpec):
        import hashlib

        from zest.exec import protocol
        from zest.state import layout

        assert self.layout is not None and self.id is not None, (
            "start() runs before items are made"
        )
        loaded = self._loaded[spec.locator.zestfile]
        layout.store_snapshot(self.layout, loaded.digest, loaded.source)
        snapshot = protocol.Snapshot(loaded.module_name, loaded.path, loaded.digest)
        run = hashlib.sha256(spec.id.encode()).hexdigest()[:16]
        log = os.path.join(self.layout.run_dir(self.id), f"{run}.log")
        return protocol.WorkItem(
            invocation=self.id,
            run=run,
            task=protocol.TaskRef(spec.full_path, spec.locator, (snapshot,)),
            log=log,
        )

    # step 9
    def finish(self) -> None:
        import sys

        try:
            if self.executor is not None:
                # a worker still busy here means we're leaving early, for example after Ctrl-C
                self.executor.close(stop=sys.exc_info()[0] is not None)
        finally:
            try:
                if self.executor is not None:
                    from zest.exec import procs

                    procs.stop_orphans()
            finally:
                try:
                    if self.layout is not None and self.id is not None:
                        import shutil

                        shutil.rmtree(self.layout.run_dir(self.id), ignore_errors=True)
                finally:
                    if self._live is not None:
                        from zest.state import live

                        live.unregister(self._live)


def _died(status: int | None, detail: str = "") -> str:
    if status is not None and status < 0:
        text = f"the worker was killed by signal {-status}"
    else:
        text = f"the worker exited with status {status} before it reported a result"
    if detail:
        text += f"\nthe worker's error output ended with:\n{detail}"
    return text


def _unknown_task(name: str, specs: dict[str, TaskSpec]) -> str:
    import difflib

    text = f"unknown task `{name}`"
    close = difflib.get_close_matches(name, list(specs), n=1)
    if close:
        return f"{text}. Did you mean `{close[0]}`?"
    return f"{text}\nrun `zest` to list the tasks"
