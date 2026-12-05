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
_STOPS_AT_LOADING = ("help", "list", "version", "where")


def closure(after: list[list[int]], index: int) -> list[int]:
    """Run `index` and everything it waits for, nearest first, each once. `after[i]` lists what run `i` waits
    for."""
    found = [index]
    for known in found:
        found.extend(i for i in after[known] if i not in found)
    return found


class Plan:
    """The runs of an invocation in the order they can run, dependencies first.

    `requests[i]` is a run, `links[i]` maps each of its `needs` parameters to the run that provides it, `after[i]`
    lists every run it waits for, and `roots` are the runs the command line asked for, in order.
    """

    __slots__ = ("after", "links", "requests", "roots")

    def __init__(self) -> None:
        self.requests: list = []
        self.links: list[dict[str, int]] = []
        self.after: list[list[int]] = []
        self.roots: list[int] = []

    def closure(self, index: int) -> list[int]:
        """Run `index` and everything it waits for, nearest first, each once."""
        return closure(self.after, index)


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
        self._pickled: dict = {}  # encoded value -> pickled value, or None when it can't be pickled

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

    def nearest_loaded(self):
        """The loaded nearest Zestfile, or None."""
        return self._loaded.get(self.zestfile) if self.zestfile else None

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

    def wanted(self) -> list[tuple[str, TaskSpec]]:
        """The requested tasks, each once, with the name as it was typed."""
        found: list[tuple[str, TaskSpec]] = []
        for (path, name), spec in zip(
            self.args.tasks, self.specs_for(self.args.tasks), strict=True
        ):
            if all(spec != seen for _, seen in found):
                found.append((f"{path}:{name}" if path is not None else name, spec))
        return found

    def expand(self, specs: list[TaskSpec]) -> Plan:
        """The requested tasks and what they `needs`, each run once, dependencies before dependants."""
        from zest.core.encoding import NotEncodable, encode
        from zest.frontend import types, values
        from zest.frontend.declarations import Needs

        plan = Plan()
        index: dict = {}
        visiting: set = set()

        def spec_of(target) -> TaskSpec:
            for path, loaded in self._loaded.items():
                for name, decl in loaded.tasks.items():
                    if decl is target:
                        return self._specs[path][name]
            raise UsageError(
                f"`needs({target!r})` doesn't name a task of the Zestfiles in this invocation"
            )

        def add(spec: TaskSpec, fixed: dict) -> int:
            keyed = []
            for name, value in sorted(fixed.items()):
                try:
                    keyed.append((name, encode(value).data))
                except NotEncodable:
                    keyed.append((name, repr(value).encode()))
            key = (spec.locator, tuple(keyed))
            if key in index:
                return index[key]
            if key in visiting:
                raise UsageError(f"`{spec.name}` depends on itself")
            visiting.add(key)
            loaded = self._loaded[spec.locator.zestfile]
            decl = loaded.tasks[spec.locator.name]
            links: dict[str, int] = {}
            after = []
            for info in types.classify(decl.fn):
                if isinstance(info.default, Needs):
                    links[info.name] = add(
                        spec_of(info.default.target), info.default.fixed
                    )
            for link in decl.links:
                after.append(add(spec_of(link.target), link.fixed))
            visiting.discard(key)
            plan.requests.append(values.Request(spec, loaded, decl, fixed))
            plan.links.append(links)
            plan.after.append(after + list(links.values()))
            index[key] = len(plan.requests) - 1
            return index[key]

        plan.roots = [add(spec, {}) for spec in specs]
        return plan

    def resolve(self, plan: Plan, allow_missing: bool = False):
        """Convert the command-line values for every run of `plan` (lifecycle step 5). Raises `UsageError`
        before any task runs."""
        from zest.frontend import values

        return values.resolve(
            plan.requests,
            self.args.values,
            self.args.passthrough,
            self.cwd,
            allow_missing=allow_missing,
            warn=self.console.warning,
        )

    def location(self, resolved) -> str:
        """The absolute output directory of a resolved run, from its parameter values alone."""
        from zest.core import ir, locations

        spec = resolved.request.spec
        template = next((s.template for s in resolved.slots if s.role == ir.OUT), None)
        return locations.run_location(
            resolved.request.loaded.directory,
            spec.full_path.rpartition(":")[2],
            template,
            resolved.assignment(),
            resolved.keyed(),
        )

    # steps 5 to 8
    def execute(self) -> int:
        from zest.core.errors import RunFailed
        from zest.exec import protocol
        from zest.exec.executors.local import failed_envelope
        from zest.exec.follow import Follower

        assert self.executor is not None, "start() runs before execute()"
        wanted = self.wanted()
        plan = self.expand([spec for _, spec in wanted])
        resolved = self.resolve(plan)
        # Runs with the same id are one run: keep the first of each and point the rest at it.
        first: dict[str, int] = {}
        same = [
            first.setdefault(run_id(r.request.spec, r), i)
            for i, r in enumerate(resolved)
        ]
        links = [
            {name: same[i] for name, i in plan.links[index].items()}
            for index in range(len(resolved))
        ]
        after = [[same[i] for i in plan.after[index]] for index in range(len(resolved))]
        typed_names = {
            same[i]: typed for i, (typed, _) in zip(plan.roots, wanted, strict=True)
        }
        # everything that can be refused is refused before the first run starts
        prepared = {i: self._prepare(r) for i, r in enumerate(resolved) if same[i] == i}
        keep_going = bool(self.args.flag("keep_going"))
        returned: dict[int, bytes | None] = {}
        failed: set[int] = set()
        for index, values in enumerate(resolved):
            if same[index] != index:
                continue
            spec = values.request.spec
            if any(i in failed for i in after[index]):
                failed.add(index)
                continue
            needs = tuple((name, returned[i], None) for name, i in links[index].items())
            item = self._item(spec, values, needs, prepared[index])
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
                failed.add(index)
                again = self._again(index, resolved, after, same, typed_names)
                self.console.failure(spec.name, envelope.error, again)
                if not keep_going:
                    break
            else:
                returned[index] = envelope.value
        return RunFailed.exit_code if self._failed else 0

    def _again(self, index, resolved, after, same, typed_names) -> str:
        """The command that reruns the failed run `index`: the task as typed for a requested task, else the
        task itself with its values. When a value fixed by a link can't be written on the command line, the
        command is the one for the task that links it."""
        from zest.core import ir
        from zest.frontend import values

        if index in typed_names:
            runs = [resolved[i] for i in closure(after, index)]
            return self._rerun(typed_names[index], runs)
        run = resolved[index]
        for value, slot in zip(run.values, run.slots, strict=True):
            if (
                value.origin == values.LINKED
                and slot.role in (ir.VALUE, ir.INTERACTIVE)
                and not values.reads_back(run, value, self.cwd)
            ):
                parent = next(
                    j
                    for j in range(len(resolved))
                    if same[j] == j and index in after[j]
                )
                return self._again(parent, resolved, after, same, typed_names)
        return self._rerun_run(run)

    def _rerun(self, typed: str, runs: list | None = None) -> str:
        """The command that runs a requested task again: the task as it was typed, the -C directory if given,
        and the `key=value` pairs and `--` arguments that some run it needs takes."""
        import shlex

        from zest.core import ir
        from zest.frontend import values

        runs = runs or []
        directory = self.args.flag("directory")
        prefix = f"-C {shlex.quote(directory)} " if directory else ""

        def taken(key: str, text: str) -> bool:
            owner, dot, name = key.rpartition(".")
            return any(
                v.name == name
                and v.origin == values.COMMAND_LINE
                and v.raw == text
                and (not dot or run.request.spec.name == owner)
                for run in runs
                for v in run.values
            )

        given = [
            shlex.quote(f"{key}={text}")
            for key, text in self.args.values
            if taken(key, text)
        ]
        if self.args.passthrough and any(
            s.role == ir.ARGS for run in runs for s in run.slots
        ):
            given.append("--")
            given.extend(shlex.quote(a) for a in self.args.passthrough)
        return " ".join(
            ["zest", *([prefix.strip()] if prefix else []), shlex.quote(typed), *given]
        )

    def _rerun_run(self, resolved) -> str:
        """The command that runs one task again with the values it received from the command line or from
        the link that reached it."""
        import shlex

        from zest.core import ir
        from zest.frontend import values

        given = [
            shlex.quote(
                f"{v.name}={v.raw if v.origin == values.COMMAND_LINE else v.encoded.text}"
            )
            for v in resolved.values
            if v.encoded is not None
            and v.role in (ir.VALUE, ir.INTERACTIVE)
            and v.origin in (values.COMMAND_LINE, values.LINKED)
        ]
        directory = self.args.flag("directory")
        prefix = [f"-C {shlex.quote(directory)}"] if directory else []
        name = shlex.quote(resolved.request.spec.name)
        return " ".join(["zest", *prefix, name, *given])

    def _prepare(self, resolved) -> tuple:
        """The converted values, pass-through arguments and output directories of a run, which are what the
        invoker can refuse before anything starts."""
        from zest.core import ir

        values, args = self._payload(resolved)
        outs = tuple(
            (slot.name, self.location(resolved))
            for slot in resolved.slots
            if slot.role == ir.OUT
        )
        return values, args, outs

    def _item(self, spec: TaskSpec, resolved, needs: tuple, prepared: tuple):
        from zest.exec import protocol
        from zest.state import layout

        assert self.layout is not None and self.id is not None, (
            "start() runs before items are made"
        )
        loaded = self._loaded[spec.locator.zestfile]
        layout.store_snapshot(self.layout, loaded.digest, loaded.source)
        snapshot = protocol.Snapshot(loaded.module_name, loaded.path, loaded.digest)
        run = run_id(spec, resolved)
        log = os.path.join(self.layout.run_dir(self.id), f"{run}.log")
        values, args, outs = prepared
        values += needs
        return protocol.WorkItem(
            invocation=self.id,
            run=run,
            task=protocol.TaskRef(spec.full_path, spec.locator, (snapshot,)),
            log=log,
            values=values,
            args=args,
            outs=outs,
        )

    def _payload(self, resolved):
        """The converted values of a run, each pickled once per invocation (J16). A value that can't be
        pickled goes as the text it came from, to be converted again where the task runs."""
        import pickle

        from zest.frontend.types import MISSING

        values = []
        for value in resolved.values:
            if value.encoded is None or value.typed is MISSING:
                continue
            key = (type(value.typed), value.encoded.data)
            payload = self._pickled.get(key, MISSING)
            if payload is MISSING:
                try:
                    payload = pickle.dumps(value.typed)
                except Exception:  # noqa: BLE001 -- any pickling failure means the worker converts it
                    payload = None
                if not value.encoded.tag.startswith("unencodable:"):
                    self._pickled[key] = payload
            if payload is not None:
                values.append((value.name, payload, None))
            else:
                try:
                    fixed = pickle.dumps(dict(resolved.request.fixed or {}))
                except Exception as e:
                    spec = resolved.request.spec
                    raise UsageError(
                        f"a value fixed by a `needs` link for `{spec.name}` can't be pickled, and "
                        f"`{value.name}` has to be converted again where the task runs: {e}. "
                        "Fix values of a plain type, for example a str, number, Path or a class "
                        "defined at the top level of the Zestfile"
                    ) from e
                values.append((value.name, None, (value.raw, self.cwd, fixed)))
        args = tuple(pickle.dumps(a) for a in resolved.args)
        return tuple(values), args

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


def run_id(spec: TaskSpec, resolved) -> str:
    """The id of a run: its task and each of its parameter values, framed with the parameter's name. The
    pass-through arguments aren't part of it. A `bind` alias with the same values as its original is the same
    run."""
    import hashlib

    identity = hashlib.sha256(spec.id.encode())
    for value in resolved.values:
        if value.encoded is not None:
            name = value.name.encode()
            data = value.encoded.data
            identity.update(len(name).to_bytes(4, "big") + name)
            identity.update(len(data).to_bytes(8, "big") + data)
    return identity.hexdigest()[:16]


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
