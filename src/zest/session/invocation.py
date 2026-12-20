"""One invocation: lifecycle steps 2 to 9, wiring the layers below together (wiki Architecture §1)."""

import difflib
import hashlib
import os
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, NamedTuple, Protocol

from zest.core import decide, ir, keys, locations
from zest.core.check import AccessSet, Reader, RunPaths, check, check_access, format_errors, static_source_conflict
from zest.core.encoding import Encoded, NotEncodable, encode, paths_in
from zest.core.errors import CheckError, RunFailed, UsageError, ZestError
from zest.core.expand import Awaiting, Deferred, Expander, Graph, Run
from zest.core.ir import RunId, TaskSpec, Write
from zest.frontend import globbing, loader, locate, lower, types, values
from zest.frontend.callbacks import NO_VALUE, Callbacks
from zest.frontend.declarations import ChooseDecl, EachDecl, Needs, TaskDecl
from zest.frontend.loader import LoadedZestfile
from zest.frontend.types import MISSING
from zest.frontend.values import Origin

if TYPE_CHECKING:
    # Annotation-only imports of modules kept off the fast path (J45).
    from zest.exec.executors.local import LocalExecutor
    from zest.exec.protocol import ErrorInfo, ResultEnvelope, WorkItem
    from zest.exec.scheduler import Restoration, Summary
    from zest.session.planning import Planner, Prepared
    from zest.state.entries import Entry
    from zest.state.fileindex import FileIndex
    from zest.state.layout import Layout
    from zest.state.logs import LogRecord

# Flags that the command answers without running tasks. A command that names tasks and has none of them runs them.
_STOPS_AT_LOADING = ("help", "list", "version", "where", "plan", "log")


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


class _StaticSource(NamedTuple):
    """What a static source lists, for the check against writes."""

    covering: Callable[[str, bool], str | None]
    """`covering(path, directory)`, see `globbing.coverage`."""
    base: str
    """The directory its patterns start from."""


class CommandLine(Protocol):
    """The parsed command line an invocation reads: the tasks and `key=value` pairs it names, what follows
    `--`, and its flags."""

    tasks: list[tuple[str | None, str]]
    values: list[tuple[str, str]]
    passthrough: list[str]

    def flag(self, key: str) -> str | bool:
        """The value of a flag, or False when it isn't given."""
        ...


class Terminal(Protocol):
    """What an invocation tells the user: warnings, run output, restored runs, failures and plain text."""

    def warning(self, text: str) -> None:
        """Show a warning."""
        ...

    def record(self, record: LogRecord) -> None:
        """Show one log record of a task."""
        ...

    def failure(self, name: str, error: ErrorInfo, rerun: str) -> None:
        """Show a failed task and the command that runs it again."""
        ...

    def restored(self, label: str, started: float, saved: float) -> None:
        """Show a run that was restored or was already up to date."""
        ...

    def not_run(self, chain: str) -> None:
        """Show a task that couldn't run because something it needs failed."""
        ...

    def text(self, text: str) -> None:
        """Write text to the standard output."""
        ...


class Invocation:
    def __init__(self, args: CommandLine, console: Terminal) -> None:
        self.args = args
        self.console = console
        self.cwd = os.getcwd()
        self.zestfile: str | None = None  # the nearest Zestfile, for tasks given without a path
        self.root: str | None = None
        self.layout: Layout | None = None
        self.index: FileIndex | None = None  # the file index, once `.zest/` is open
        self.used: list[tuple[str, float]] = []  # entries restored or found up to date, and the seconds each saved
        self.stored: list[tuple[str, int]] = []  # entries stored by this invocation, and their sizes
        self.id: str | None = None
        self.executor: LocalExecutor | None = None
        self._live: str | None = None
        self._loaded: dict[str, LoadedZestfile] = {}  # Zestfile path -> its loaded form
        self._specs: dict[str, dict[str, TaskSpec]] = {}
        self._linked: dict[str, TaskSpec] = {}  # specs of tasks that links reach without a public name, by key
        self._failed = False
        self._evaluated: dict[str, ResultEnvelope] = {}  # runs finished while sources are evaluated, by run id
        self._plain_names: dict[str, str] = {}  # key -> name of a linked spec before `_separate_names`
        self._unusable: set[str] = set()  # source runs that failed or couldn't run
        self._dropped: list[tuple[str, str]] = []  # requested tasks left out under -k: (task, failed source name)
        self._pickled: dict = {}  # encoded value -> pickled value, or None when it can't be pickled
        self.callbacks: Callbacks | None = None
        self._access: AccessSet | None = None  # the writes and reads of the graph, once it is expanded
        self._written: list[tuple[RunPaths, Write]] = []  # every write of a run that passed the access check
        self._static: dict[str, tuple[RunPaths, _StaticSource]] = {}  # static source runs: label, what they list

    def locate(self) -> None:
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

    def rerun_for(self, spec: TaskSpec) -> bool:
        """Whether `--rerun` applies to the runs of a task: to every task, or to the ones it lists by name."""
        flag = self.args.flag("rerun")
        if flag is True:
            return True
        return bool(flag) and spec.name in str(flag).split(",")

    def will_execute(self) -> bool:
        """Whether the command will run tasks: it names tasks and has none of the flags in `_STOPS_AT_LOADING`."""
        return bool(self.args.tasks) and not any(self.args.flag(f) for f in _STOPS_AT_LOADING)

    def start(self) -> None:
        """Create `.zest/` and start the first worker, so its start-up overlaps loading."""
        # Kept off the fast path (J45): the executor and scheduler (subprocess, threading) and zest.state.
        from zest.exec import procs
        from zest.exec.executors.local import LocalExecutor
        from zest.state import layout, live

        assert self.root is not None, "locate() runs before start()"
        # Kept off the fast path (J45): zest.state.
        from zest.state.fileindex import FileIndex

        self.layout = layout.ensure(self.root)
        self.index = FileIndex(self.layout)
        self.id = layout.new_invocation_id()
        self._live = live.register(self.layout, self.id)
        os.makedirs(self.layout.run_dir(self.id), exist_ok=True)
        procs.subreap()
        self.executor = LocalExecutor(self.layout, self.id, self.root)
        self.executor.prestart()

    def open_state(self) -> bool:
        """Open the `.zest/` that exists, without creating it. Returns False when the project has none. A command
        that runs nothing uses this to look up cached results; looking them up can refresh memos inside `.zest/`,
        such as the file index's stamp and code digests."""
        if self.layout is None:
            # Kept off the fast path (J45): zest.state.
            from zest.state import layout
            from zest.state.fileindex import FileIndex

            if self.root is None or not os.path.isdir(layout.Layout(self.root).zest):
                return False
            self.layout = layout.Layout(self.root)
            self.index = FileIndex(self.layout)
        return True

    def load(self) -> None:
        assert self.root is not None, "locate() runs before load()"
        self.callbacks = Callbacks(self.cwd)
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
            lowered = lower.lower(loaded, self.callbacks, self.root)
            self._specs[path] = lowered.public
            for key, spec in lowered.linked.items():
                self._linked.setdefault(key, spec)
        self._separate_names()

    def _separate_names(self) -> None:
        """Tell apart two sources that no name reaches and that would be shown alike, such as
        `source('config.toml')` of two Zestfiles, by the path of the Zestfile that owns them."""
        shown: dict[str, list[str]] = {}
        for key, spec in self._linked.items():
            self._plain_names.setdefault(key, spec.name)
            shown.setdefault(self._plain_names[key], []).append(key)
        for name, group in shown.items():
            files = {self._linked[k].locator.zestfile for k in group}
            for key in group:
                spec = self._linked[key]
                if len(group) == 1:
                    new = name
                elif len(files) > 1:
                    new = f"{_relative(spec.locator.zestfile, self.cwd)}: {name}"
                else:
                    new = spec.locator.name  # alike within one Zestfile: its link path tells them apart
                self._linked[key] = spec._replace(name=new)

    def nearest_loaded(self) -> LoadedZestfile | None:
        """The loaded nearest Zestfile, or None."""
        return self._loaded.get(self.zestfile) if self.zestfile else None

    def default_specs(self) -> dict[str, TaskSpec]:
        return self._specs.get(self.zestfile, {}) if self.zestfile else {}

    def _resolve(self, path: str | None, name: str) -> TaskSpec:
        zestfile = locate.zestfile_at(path, self.cwd) if path is not None else self.zestfile
        specs = self._specs.get(zestfile, {})
        if name in specs:
            return specs[name]
        raise UsageError(_unknown_task(name, specs))

    def specs_for(self, tasks: list[tuple[str | None, str]]) -> list[TaskSpec]:
        return [self._resolve(path, name) for path, name in tasks]

    def wanted(self) -> list[tuple[str, TaskSpec]]:
        """The requested tasks, each once, with the name as it was typed."""
        found: list[tuple[str, TaskSpec]] = []
        for (path, name), spec in zip(self.args.tasks, self.specs_for(self.args.tasks), strict=True):
            if all(spec != seen for _, seen in found):
                found.append((f"{path}:{name}" if path is not None else name, spec))
        return found

    def expand(self, specs: list[TaskSpec]) -> Plan:
        """The requested tasks and what they `needs`, each run once, dependencies before dependants.

        This is the declared shape of the tasks, for `--help`: it doesn't sweep values or pick the branch of a
        `choose`, so every branch is a dependency."""
        plan = Plan()
        index: dict = {}
        visiting: set = set()

        callbacks = self.callbacks
        assert callbacks is not None, "load() runs before expand()"
        every = self.all_specs()
        by_decl: dict[int, TaskSpec] = {}
        for key, (_, known) in callbacks.tasks.items():
            by_decl.setdefault(id(known), every[key])

        def spec_of(target: object) -> TaskSpec:
            if id(target) in by_decl:
                return by_decl[id(target)]
            raise UsageError(f"`needs({target!r})` doesn't name a task of the Zestfiles in this invocation")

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
            loaded, decl = callbacks.tasks[spec.table_key]
            links: dict[str, int] = {}
            after: list[int] = []
            declared: list[int] = []

            def follow(link: Needs) -> list[int]:
                """The runs a link depends on: its target or every branch of a choice, and the tasks `each`
                takes its values from."""
                target = link.target
                targets = list(target.branches.values()) if isinstance(target, ChooseDecl) else [target]
                plain = {k: v for k, v in link.fixed.items() if not isinstance(v, EachDecl)}
                found = [add(spec_of(t), plain) for t in targets]
                found += [
                    add(spec_of(v.arg), {})
                    for v in link.fixed.values()
                    if isinstance(v, EachDecl) and isinstance(v.arg, TaskDecl)
                ]
                return found

            for info in types.classify(decl.fn):
                if isinstance(info.default, Needs):
                    found = follow(info.default)
                    links[info.name] = found[0]
                    after.extend(found)
            for link in decl.links:
                declared.extend(follow(link))
            visiting.discard(key)
            plan.requests.append(values.Request(spec, loaded, decl, fixed))
            plan.links.append(links)
            plan.after.append(declared + after)
            index[key] = len(plan.requests) - 1
            return index[key]

        plan.roots = [add(spec, {}) for spec in specs]
        return plan

    def resolve(self, plan: Plan, allow_missing: bool = False) -> list[values.Resolved]:
        """Convert the command-line values for every run of `plan` (wiki Architecture §1,
        *Lifecycle of an invocation*, step 5). Raises `UsageError`
        before any task runs."""
        return values.resolve(
            plan.requests,
            self.args.values,
            self.args.passthrough,
            self.cwd,
            allow_missing=allow_missing,
            warn=self.console.warning,
        )

    def all_specs(self) -> dict[str, TaskSpec]:
        """Every loaded task spec, by key, including the sources and tasks that links reach without a public
        name. A task's key is the id of the task its Zestfile binds to the spec's name, which is the spec's `id`
        except for an alias made with `bind`."""
        found = {spec.table_key: spec for specs in self._specs.values() for spec in specs.values()}
        return {**self._linked, **found}

    @staticmethod
    def key_of(spec: TaskSpec) -> str:
        """The key of a spec in the table `all_specs` returns."""
        return spec.table_key

    def expand_graph(self, evaluate: str = "") -> tuple[Expander, Graph, list[tuple[str, TaskSpec]]]:
        """Expand the requested tasks into a graph of runs (wiki Architecture §1,
        *Lifecycle of an invocation*, steps 5 and 7).

        `evaluate` says which sources are evaluated, on local workers, while the graph is built (step 6 there):
        none (""), only those a requested run sweeps one of its own parameters over ("sweeps"), or every
        source that needs no task, after which the fan-outs that wait for them are expanded ("all"). A
        source that fails is reported and `failed()` is then True. Without `--keep-going` the graph is left
        as far as it was expanded and isn't checked.

        Returns the expander, the graph and the requested tasks as typed. Raises `UsageError` for a value
        or a name that no task takes, or a sweep over a source that isn't evaluated, `CheckError` for a
        structural error in the graph, and `RunFailed` when a source that a sweep needs fails.
        """
        assert self.callbacks is not None, "load() runs before expand_graph()"
        wanted = self.wanted()
        specs = self.all_specs()
        typed = {self.key_of(spec): text for text, spec in wanted}
        expander = Expander(specs, dict(self.args.values), self.callbacks)
        requested = [self.key_of(spec) for _, spec in wanted]
        keep_going = bool(self.args.flag("keep_going"))
        self._dropped = []
        while True:
            try:
                graph = expander(requested)
                break
            except Awaiting as waiting:
                if not evaluate:
                    raise UsageError(
                        f"`{waiting.task}` sweeps `{waiting.param}` over a source, which this command doesn't evaluate"
                    ) from None
                if not self._evaluate_sweep(expander, waiting, typed):
                    if not keep_going or waiting.requested not in requested:
                        raise RunFailed("a source that a sweep needs failed") from None
                    requested.remove(waiting.requested)  # it can't expand: it isn't run, the others go on
                    producer = specs[expander.graph.runs[waiting.producer].task]
                    self._dropped.append((specs[waiting.requested].name, producer.name))
                    if not self.args.flag("plan"):
                        self.console.not_run(typed[waiting.requested])
        self._check_access(graph)
        if evaluate == "all":
            self._evaluate_sources(expander, graph, _Hooks(self, graph, typed))
            if self._failed and not self.args.flag("keep_going"):
                return expander, graph, wanted
        used = [specs[run.task] for run in graph.runs.values()]
        if self.args.passthrough and not any(s.role == ir.Role.ARGS for spec in used for s in spec.params):
            raise UsageError(
                "nothing in this invocation takes arguments after `--`\n"
                "add a `*args` parameter to a task that should take them"
            )
        errors = check(graph, specs)
        if errors:
            raise errors[0]
        files = {spec.locator.zestfile: self._loaded[spec.locator.zestfile] for spec in used}
        values.warn_conflicts(files.values(), self.console.warning)
        return expander, graph, wanted

    def run_paths(self, graph: Graph, run_ids: Sequence[RunId], reads: bool = True) -> list[RunPaths]:
        """What each of the runs `run_ids` writes and, when `reads`, the `Path` values it receives, as `RunPaths`.
        A source writes nothing, and is left out when it receives no `Path`.

        Raises:
            UsageError: a `@creates` path or an output template names a value the task doesn't have.
        """
        specs = self.all_specs()
        found = []
        for run_id in run_ids:
            run = graph.runs[run_id]
            spec = specs[run.task]
            writes = []
            if spec.kind != ir.Kind.SOURCE:
                directory = self._loaded[spec.locator.zestfile].directory
                assignment = dict(run.assignment)
                if any(p.role == ir.Role.OUT for p in spec.params):
                    template = spec.outputs.template
                    hashed = template is None or "{hash}" in template
                    writes.append(ir.Write(self.run_location(graph, run_id), ir.WriteKind.OUT, hashed))
                for template in spec.outputs.creates:
                    rendered = locations.render_template(template, assignment, run.keyed)
                    writes.append(ir.Write(locations.templated_location(directory, rendered), ir.WriteKind.CREATES))
            read = [p for _, enc in run.own for p in paths_in(enc)] if reads else []
            if spec.kind == ir.Kind.SOURCE and not read:
                continue
            keyed = tuple((n, e.data) for n, e in run.assignment if n in run.keyed)
            found.append(
                RunPaths(
                    run_id,
                    _label(spec.name, run.own),
                    spec.name,
                    run.task,
                    tuple(writes),
                    tuple(read),
                    Reader.TASK,
                    keyed,
                )
            )
        return found

    def _check_access(self, graph: Graph) -> None:
        """Check the writes and the `Path` reads of every run in the graph, before anything runs.

        Raises:
            CheckError: two runs write the same place, one reads what another writes without being ordered, or
                a static source covers a path a task writes.
        """
        access = self._access = AccessSet(graph)
        self._written = []
        self._static = {}
        runs = self.run_paths(graph, graph.order)
        errors = check_access(graph, runs, access)
        errors += self._static_errors(graph, graph.order, runs)
        for run_id, envelope in self._evaluated.items():
            errors += self._source_errors(run_id, envelope)
        if errors:
            raise CheckError(format_errors(errors))

    def _static_errors(self, graph: Graph, run_ids: Sequence[RunId], runs: list[RunPaths]) -> list[CheckError]:
        """The errors for static sources among `run_ids` that cover a path some run writes, and for writes of
        `runs` that a static source covers. `runs` are the runs `run_ids` give, as `run_paths` returns them.

        A static source lists files by name, so a path a task creates is in it from the first invocation, whether
        or not the file exists yet. Records the writes it saw, for static sources that are added later.
        """
        assert self.callbacks is not None
        specs = self.all_specs()
        added = []
        for run_id in run_ids:
            run = graph.runs[run_id]
            decl = self.callbacks.tasks[run.task][1]
            if decl.static is None or specs[run.task].kind != ir.Kind.SOURCE:
                continue
            spec = specs[run.task]
            base = spec.locator.directory or os.path.dirname(spec.locator.zestfile)
            label = RunPaths(run_id, spec.name, spec.name, run.task, (), (), Reader.STATIC)
            skip = loader.owner_locations(decl.owner)
            covering = globbing.coverage(decl.static[0], base, decl.static[2], skip)
            added.append((run_id, label, _StaticSource(covering, base)))
        new = [(r, w) for r in runs for w in r.writes]
        errors = []

        def conflicts(
            label: RunPaths, source: _StaticSource, writes: Sequence[tuple[RunPaths, Write]]
        ) -> list[CheckError]:
            found = []
            for r, w in writes:
                pattern = source.covering(w.path, w.kind != ir.WriteKind.CREATES)
                if pattern is not None:
                    found.append(static_source_conflict(label, w.path, r, w, pattern, source.base))
            return found

        for _, label, source in added:
            errors += conflicts(label, source, self._written)
        for label, source in (*self._static.values(), *((a, b) for _, a, b in added)):
            errors += conflicts(label, source, new)
        if not errors:
            self._static.update({run_id: (label, source) for run_id, label, source in added})
            self._written.extend(new)
        return errors

    def _source_errors(self, run_id: str, envelope: ResultEnvelope) -> list[CheckError]:
        """The errors for a source function that finished and returns a path another run writes without being
        ordered against it. The returned paths are recorded as reads of the source. A static source isn't
        recorded: the check against what it could list covers the paths it lists (`_static_errors`)."""
        access = self._access
        if access is None or not envelope.paths:
            return []
        found = access.graph.runs[run_id]
        spec = self.all_specs()[found.task]
        assert self.callbacks is not None
        decl = self.callbacks.tasks[found.task][1]
        if decl.static is not None:
            return []
        paths = tuple(envelope.paths)
        return access.add_reads(RunPaths(run_id, spec.name, spec.name, found.task, (), paths, Reader.SOURCE))

    def failed(self) -> bool:
        """Whether a task or source has failed in this invocation."""
        return self._failed

    def run_location(self, graph: Graph, run_id: str) -> str:
        """The absolute output directory of a run, from its parameter values alone."""
        run = graph.runs[run_id]
        spec = self.all_specs()[run.task]
        directory = self._loaded[spec.locator.zestfile].directory
        task = spec.full_path.rpartition(":")[2]
        template = next(
            (s.default.text for s in spec.params if s.role == ir.Role.OUT and s.default is not None),
            None,
        )
        if template is None:
            return locations.default_location(directory, task, run.location_hash)
        return locations.run_location(directory, task, template, dict(run.assignment), run.keyed)

    def locations_of(self, graph: Graph, spec: TaskSpec) -> list[str]:
        """The output directories of the requested runs of a task."""
        key = self.key_of(spec)
        found = []
        for r in graph.requested:
            if graph.runs[r].task != key:
                continue
            if any(p.role == ir.Role.OUT for p in spec.params):
                found.append(self.run_location(graph, r))
            found.extend(w.path for w in self.run_paths(graph, [r], False)[0].writes if w.kind == ir.WriteKind.CREATES)
        return found

    def plan(self) -> list[tuple[str, str, str, str]] | None:
        """What a run would do, as (task, number of runs or "?", outcome, reason) for each task. Sources are
        evaluated while the graph is built, so that the number of runs is known.

        A source that fails is reported. Without `--keep-going` there is no plan and the result is None. With
        it, the plan shows the source as failed and what depends on it as not run, and `failed()` is True.
        """
        try:
            _, graph, _ = self.expand_graph("all")
        except RunFailed:
            return None
        if self._failed and not self.args.flag("keep_going"):
            return None
        return self._plan_rows(graph)

    def _sources_of(self, graph: Graph, run_id: str) -> set[str] | None:
        """The run and the sources it needs, or None when it needs a task or a fan-out that isn't expanded."""
        specs = self.all_specs()
        found = [run_id]
        for known in found:
            if specs[graph.runs[known].task].kind != ir.Kind.SOURCE:
                return None
            for edge in graph.edges.get(known, ()):
                if edge.node is not None:
                    return None
                found.extend(p for p in edge.producers if p not in found)
        return set(found)

    def _evaluate_sweep(self, expander: Expander, waiting: Awaiting, typed: dict[str, str]) -> bool:
        """Evaluate the source a task sweeps one of its own parameters over, and give its values to the
        expander. Returns False when the source fails, after reporting it. Without `--keep-going` nothing
        goes on after a failure; with it, a sweep that has no values can't be expanded either, so the
        invocation ends.

        Raises:
            UsageError: the source needs a task, which hasn't run, or its result can't be swept over.
        """
        # Kept off the fast path (J45): zest.exec.
        from zest.exec import protocol

        graph = expander.graph
        closure = self._sources_of(graph, waiting.producer)
        specs = self.all_specs()
        name = specs[graph.runs[waiting.producer].task].name
        if closure is None:
            raise UsageError(
                f"`{waiting.task}` sweeps `{waiting.param}` over `{name}`, which needs a task, so its values aren't "
                "known before that task runs. Sweep over a source that needs no task, or give the values to "
                "`each(...)` on a `needs` link, where they can wait"
            )
        hooks = _Hooks(self, graph, typed)
        if waiting.producer not in self._evaluated:
            hooks.prepare()
            self._run_sources(expander, graph, hooks, closure - self._evaluated.keys(), False)
        found = self._evaluated.get(waiting.producer)
        if found is None or found.status != protocol.Status.OK:
            return False
        assert self.callbacks is not None
        got = self.callbacks.result_values(found.value, waiting.task, name, "source")
        if not isinstance(got, list):
            raise UsageError(got.message)
        expander.supply(waiting.producer, got)
        return True

    def _run_sources(self, expander: Expander, graph: Graph, hooks: _Hooks, todo: set[str], keep_going: bool) -> None:
        """Evaluate the source runs `todo`, which need nothing but each other, one worker at a time, and keep
        the envelopes of the ones that finish, failed or not, in `_evaluated`."""
        # Kept off the fast path (J45): the executor and scheduler (subprocess, threading).
        from zest.exec import scheduler

        if not todo:
            return
        if self.executor is None:
            self.start()
        assert self.executor is not None
        sched = scheduler.Scheduler(
            graph,
            self.all_specs(),
            expander,
            self.executor,
            hooks,
            keep_going=keep_going,
            only=todo,
            done=self._evaluated,
        )
        hooks.checking_sources = True
        try:
            summary = sched.run()
        finally:
            hooks.checking_sources = False
        if hooks.check_failures:
            raise CheckError("\n".join(hooks.check_failures))
        for run_id, status in summary.status.items():
            if run_id in summary.results and status in (scheduler.RunStatus.DONE, scheduler.RunStatus.FAILED):
                self._evaluated[run_id] = summary.results[run_id]
            if status != scheduler.RunStatus.DONE:
                self._unusable.add(run_id)

    def _evaluate_sources(self, expander: Expander, graph: Graph, hooks: _Hooks) -> None:
        """Evaluate every source that needs no task, on local workers, and expand the
        fan-outs that wait for them, until nothing more can be evaluated now.

        A source that needs a task is left to the scheduler, as the task has to run first. The finished runs
        are kept in `_evaluated`, for the scheduler to take as done. A source that fails, or whose result
        can't be fanned out over, is reported and sets `_failed`; it is kept in `_evaluated` as failed.
        Without `--keep-going` the step stops there.
        """
        # Kept off the fast path (J45): zest.exec.
        from zest.exec import protocol
        from zest.exec.protocol import ErrorInfo

        specs = self.all_specs()
        keep_going = bool(self.args.flag("keep_going"))
        skipped: set[str] = set()  # fan-outs that can't expand

        hooks.prepare()
        while True:
            todo: set[str] = set()
            for run_id in graph.order:
                if specs[graph.runs[run_id].task].kind == ir.Kind.SOURCE and run_id not in self._evaluated:
                    todo.update(self._sources_of(graph, run_id) or ())
            todo -= self._evaluated.keys()
            todo -= self._unusable
            self._run_sources(expander, graph, hooks, todo, keep_going)
            if self._failed and not keep_going:
                return
            ready = [
                n for n in graph.deferred.values() if n.id not in skipped and all(self._ok(p) for _, p in n.awaiting)
            ]
            known: dict[str, ResultEnvelope] = {}
            for n in graph.deferred.values():
                if n.id in skipped or n in ready:
                    continue
                found = {p: hooks.known_result(p, self._evaluated) for _, p in n.awaiting if not self._ok(p)}
                if all(v is not None for v in found.values()):
                    known.update({p: v for p, v in found.items() if v is not None})
                    ready.append(n)
            if not ready and not todo:
                return
            for node in ready:
                try:
                    values = hooks.fan_out(node, {**self._evaluated, **known})
                    delta = expander.deferred(graph, node.id, values)
                except UsageError as e:
                    skipped.add(node.id)
                    self._unusable.add(node.consumer)
                    error = ErrorInfo("FanOutFailed", str(e), "", True)
                    self._evaluated[node.consumer] = protocol.ResultEnvelope(
                        node.consumer, protocol.Status.FAILED, error=error
                    )
                    hooks.failed(node.consumer, error)
                    if not keep_going:
                        return
                    continue
                problem = hooks.check_added([r.id for r in delta.runs])
                if problem is not None:
                    raise CheckError(problem)
                hooks.assume({p: known[p] for _, p in node.awaiting if p in known})
            hooks.prepare()

    def _ok(self, run_id: str) -> bool:
        """Whether a run finished while sources were evaluated and succeeded."""
        # Kept off the fast path (J45): zest.exec.
        from zest.exec import protocol

        found = self._evaluated.get(run_id)
        return found is not None and found.status == protocol.Status.OK

    def _plan_rows(self, graph: Graph) -> list[tuple[str, str, str, str]]:
        """(task, count, outcome, reason) for each task in the graph, in the order its first run is needed.

        A fan-out that waits for a result is listed before the run that consumes it, with a count of "?".
        """
        # Kept off the fast path (J45): zest.exec.
        from zest.exec import protocol

        specs = self.all_specs()
        order: dict[str, list] = {}
        waiting: set[str] = set()
        broken = {r: e for r, e in self._evaluated.items() if e.status != protocol.Status.OK and r in graph.runs}
        label = {
            r: f"{'source' if specs[graph.runs[r].task].kind == ir.Kind.SOURCE else 'task'} {specs[graph.runs[r].task].name}"
            for r in broken
        }
        blocked: dict[str, str] = {}  # run -> what it waits for that failed
        blocked_tasks: dict[str, str] = {}  # task of a deferred fan-out -> the same
        changed = True
        while changed:  # a run added by expansion can come after the runs that wait for it
            changed = False
            for run_id in graph.order:
                if run_id in blocked or run_id in broken:
                    continue
                for edge in graph.edges.get(run_id, ()):
                    producers = list(edge.producers)
                    if edge.node is not None:
                        producers.extend(p for _, p in graph.deferred[edge.node].awaiting)
                    hit = next((p for p in producers if p in broken or p in blocked), None)
                    if hit is not None:
                        blocked[run_id] = label.get(hit) or blocked[hit]
                        if edge.node is not None:
                            blocked_tasks[graph.deferred[edge.node].task] = blocked[run_id]
                        changed = True
                        break
        for run_id in graph.order:
            for edge in graph.edges.get(run_id, ()):
                if edge.node is not None:
                    order.setdefault(graph.deferred[edge.node].task, [])
                    waiting.add(graph.deferred[edge.node].task)
            order.setdefault(graph.runs[run_id].task, []).append(run_id)
        rows = []
        for tid, runs in order.items():
            spec = specs[tid]
            failures = [broken[r] for r in runs if r in broken]
            if failures:
                error = failures[0].error
                reason = (
                    error.message.splitlines()[0] if error and error.type == "FanOutFailed" else "evaluation failed"
                )
                rows.append((spec.name, str(len(runs)), "failed", reason))
                continue
            culprit = blocked_tasks.get(tid) or next((blocked[r] for r in runs if r in blocked), None)
            if culprit is not None:
                rows.append((spec.name, "?" if tid in waiting else str(len(runs)), "not run", f"{culprit} failed"))
                continue
            pending = _pending_run(graph, runs)
            facts = decide.RunFacts(kind=spec.kind, flags=spec.flags, pending=pending)
            decision = decide.action_for(facts)
            count = "?" if tid in waiting else str(len(runs))
            rows.append((spec.name, count, decision.action, _reason(decision, graph, specs)))
        shown = {row[0] for row in rows}
        for name, source in self._dropped:
            if source not in shown:
                rows.append((source, "1", "failed", "evaluation failed"))
                shown.add(source)
            rows.append((name, "?", "not run", f"source {source} failed"))
        return rows

    def execute(self) -> int:
        # Kept off the fast path (J45): the executor and scheduler (subprocess, threading).
        from zest.exec import scheduler

        assert self.executor is not None, "start() runs before execute()"
        try:
            expander, graph, wanted = self.expand_graph("all")
        except RunFailed:
            return RunFailed.exit_code
        if self._failed and not self.args.flag("keep_going"):
            return RunFailed.exit_code
        typed = {self.key_of(spec): text for text, spec in wanted}
        specs = self.all_specs()
        for run in graph.runs.values():
            if specs[run.task].outputs.modifies:
                raise UsageError(
                    f"`{specs[run.task].name}` uses `@modifies`, which this version of Zest can't run\n"
                    "run it by hand, or declare the files it writes with `Out` or `@creates`"
                )
        hooks = _Hooks(self, graph, typed)
        hooks.prepare()
        sched = scheduler.Scheduler(
            graph,
            self.all_specs(),
            expander,
            self.executor,
            hooks,
            keep_going=bool(self.args.flag("keep_going")),
            done=self._evaluated,
        )
        summary = sched.run()
        self._show_sources(graph, summary)
        return RunFailed.exit_code if self._failed else 0

    def _show_sources(self, graph: Graph, summary: Summary) -> None:
        """Print the result of each source the command line named: one line for each item of a list or tuple,
        else the text of the result."""
        # Kept off the fast path (J45): pickle.
        import pickle

        # Kept off the fast path (J45): the executor and scheduler (subprocess, threading).
        from zest.exec import scheduler

        specs = self.all_specs()
        for run_id in graph.requested:
            envelope = summary.results.get(run_id)
            if (
                specs[graph.runs[run_id].task].kind != ir.Kind.SOURCE
                or summary.status.get(run_id) != scheduler.RunStatus.DONE
            ):
                continue
            assert envelope is not None
            result = pickle.loads(envelope.value) if envelope.value is not None else None
            if result is None:
                continue
            items = result if isinstance(result, (list, tuple)) else [result]
            self.console.text("".join(f"{item}\n" for item in items))

    def loaded(self, zestfile: str) -> LoadedZestfile:
        """The loaded form of a Zestfile that was loaded."""
        return self._loaded[zestfile]

    def mark_failed(self) -> None:
        """Record that a task failed, so the invocation exits with the failure code."""
        self._failed = True

    def rerun_command(self, typed: str, given: tuple[str, ...] = (), passthrough: bool = False) -> str:
        """The command that runs the task again: the task as it was typed, the -C directory if given, the
        `key=value` pairs, and the arguments after `--` when `passthrough`."""
        directory = self.args.flag("directory")
        parts = ["zest"]
        if isinstance(directory, str) and directory:
            parts.append(f"-C {shlex.quote(directory)}")
        parts.append(shlex.quote(typed))
        parts.extend(shlex.quote(g) for g in given)
        if passthrough and self.args.passthrough:
            parts.append("--")
            parts.extend(shlex.quote(a) for a in self.args.passthrough)
        return " ".join(parts)

    _rerun = rerun_command

    def typed_name(self, spec: TaskSpec) -> str:
        """How to name a task on the command line: by name in the nearest Zestfile, else with its directory."""
        if spec.locator.zestfile == self.zestfile:
            return spec.name
        directory = os.path.relpath(os.path.dirname(spec.locator.zestfile), self.cwd)
        return f"{directory}:{spec.name}"

    def pickled(self, value: object, encoded: Encoded) -> bytes | None:
        """The pickled form of a converted value, made once per invocation for equal values (J16), or None when
        it can't be pickled."""
        # Kept off the fast path (J45): pickle.
        import pickle

        key = (type(value), encoded.data)
        payload = self._pickled.get(key, MISSING)
        if payload is MISSING:
            try:
                payload = pickle.dumps(value)
            except Exception:  # noqa: BLE001 -- any pickling failure means the worker converts it
                payload = None
            if not encoded.tag.startswith("unencodable:"):
                self._pickled[key] = payload
        return payload

    def _payload(self, resolved: values.Resolved) -> tuple[tuple[tuple, ...], tuple[bytes, ...]]:
        """The converted values of a resolved run and its pass-through arguments. A value that can't be
        pickled goes as the text it came from, to be converted again where the task runs."""
        # Kept off the fast path (J45): pickle.
        import pickle

        values = []
        for value in resolved.values:
            if value.encoded is None or value.typed is MISSING:
                continue
            payload = self.pickled(value.typed, value.encoded)
            if payload is not None:
                values.append((value.name, payload, None))
            else:
                values.append(
                    self.again_entry(
                        value.name,
                        value.raw,
                        resolved.request.fixed,
                        resolved.request.spec.name,
                    )
                )
        args = tuple(pickle.dumps(a) for a in resolved.args)
        return tuple(values), args

    def again_entry(self, name: str, text: str | None, fixed: Mapping[str, object] | None, task: str) -> tuple:
        """The entry of a value the worker converts again: the text it came from (None for a default or a
        value a link fixed), the directory `zest` ran in and the pickled values the link fixed.

        Raises:
            UsageError: a value fixed by a link can't be pickled.
        """
        # Kept off the fast path (J45): pickle.
        import pickle

        try:
            pickled = pickle.dumps(dict(fixed or {}))
        except Exception as e:
            raise UsageError(
                f"a value fixed by a `needs` link for `{task}` can't be pickled, and "
                f"`{name}` has to be converted again where the task runs: {e}. "
                "Fix values of a plain type, for example a str, number, Path or a class "
                "defined at the top level of the Zestfile"
            ) from e
        return (name, None, (text, self.cwd, pickled))

    def finish(self) -> None:
        """Writes the usage record and the file index, evicts if the cache is over its size, and closes the
        executors (wiki Architecture §1, *Lifecycle of an invocation*, step 9)."""
        try:
            self._write_state()
        finally:
            self._close()

    def _write_state(self) -> None:
        """Write the usage record and the file index, which are the invocation's last writes to `.zest/`."""
        if self.layout is None or self.id is None:
            return
        # Kept off the fast path (J45): zest.state.
        from zest.state import usage

        try:
            if self.index is not None:
                self.index.save()
            usage.write(self.layout, self.id, [usage.Used(e, t) for e, t in self.used], self.stored)
        except OSError:
            pass

    def _close(self) -> None:
        try:
            if self.executor is not None:
                # a worker still busy here means we're leaving early, for example after Ctrl-C
                self.executor.close(stop=sys.exc_info()[0] is not None)
        finally:
            try:
                if self.executor is not None:
                    # Kept off the fast path (J45): the executor and scheduler (subprocess, threading).
                    from zest.exec import procs

                    procs.stop_orphans()
            finally:
                try:
                    if self.layout is not None and self.id is not None:
                        # shutil imports the compression modules, which the fast path doesn't need.
                        import shutil

                        shutil.rmtree(self.layout.run_dir(self.id), ignore_errors=True)
                finally:
                    if self._live is not None:
                        # Kept off the fast path (J45): zest.state.
                        from zest.state import live

                        live.unregister(self._live)


_NOT_RUN_SHOWN = 10  # requested tasks listed as not run after a failure


def _label(name: str, own: Sequence[tuple[str, Encoded]]) -> str:
    """A run as shown in a message: its task and the values it receives."""
    shown = [f"{n}={e.text}" for n, e in own][:4]
    if len(own) > 4:
        shown.append("\u2026")
    return f"{name} ({' '.join(shown)})" if shown else name


def _run_label(name: str, own: Sequence[tuple[str, Encoded]]) -> str:
    """A run as the restored line names it: its task and every value it receives."""
    given = [f"{n}={e.text}" for n, e in own]
    return f"{name} ({' '.join(given)})" if given else name


_REASONS: dict[decide.Reason, str] = {
    decide.Reason.SOURCE: "evaluated on every invocation",
    decide.Reason.INTERACTIVE: "interactive",
    decide.Reason.DOWNSTREAM_OF_INTERACTIVE: "downstream of an interactive run",
    decide.Reason.RERUN: "--rerun",
    decide.Reason.ALWAYS: "always runs",
    decide.Reason.NOT_CACHED: "not cached",
    decide.Reason.MODIFIES: "modifies files",
    decide.Reason.NO_ENTRY: "no entry yet",
    decide.Reason.UP_TO_DATE: "up to date",
    decide.Reason.RESTORE: "restore",
}


def _values_behind(run: Run, template: str | None) -> tuple[tuple[str, str, str], ...]:
    """The (name, tag, text) of the values that the location `template` gives a run depends on."""
    names = set(locations.values_behind(template, (n for n, _ in run.assignment), run.keyed))
    return tuple((n, e.tag, e.text) for n, e in run.assignment if n in names)


def _blocked_message(task: str, paths: list[str], start: str) -> str:
    """The error for a restore that would replace or remove files Zest has no copy of."""
    shown = ", ".join(f"`{_relative(p, start)}`" for p in paths[:3])
    if len(paths) > 3:
        shown += f" and {len(paths) - 3} more"
    them = "them" if len(paths) > 1 else "it"
    return (
        f"`{task}` can't be restored from the cache without replacing or removing {shown}, which Zest has no "
        f"copy of\ndelete {them}, or run the task again with `--force` to replace or remove {them}"
    )


def _relative(path: str, start: str) -> str:
    """`path` relative to `start`, or `path` itself when there is no relative form (another drive)."""
    try:
        return os.path.relpath(path, start)
    except ValueError:
        return path


def _pending_run(graph: Graph, runs: list) -> str | None:
    """A run that has to finish before the runs of a task have known inputs, or None."""
    for run_id in runs:
        for edge in graph.edges.get(run_id, ()):
            if edge.node is not None:
                return graph.deferred[edge.node].awaiting[0][1]
            if edge.producers:
                return edge.producers[0]
    return None


def _reason(decision: decide.Decision, graph: Graph, specs: dict[str, TaskSpec]) -> str:
    """The text `--plan` shows for why a run got its decision.

    `Reason.PENDING` is worded from the pending run's task name. Every other reason is worded from `_REASONS`,
    which leaves out `Reason.PENDING`.

    Args:
        decision: The decision to explain.
        graph: The graph holding the runs, used to find the pending run's task.
        specs: The task specs by id, used to find the pending task's name.

    Returns:
        The reason as one phrase.
    """
    if decision.reason == decide.Reason.PENDING:
        name = specs[graph.runs[decision.detail[0]].task].name
        return f"its inputs depend on `{name}`, which hasn't run yet"
    return _REASONS[decision.reason]


class _Hooks:
    """What the scheduler asks of the invocation: work items, fan-out values and reporting."""

    def __init__(self, inv: Invocation, graph: Graph, typed: dict[str, str]) -> None:
        self.inv = inv
        self.graph = graph
        self.typed = typed  # task key -> the task as typed on the command line
        self.specs = inv.all_specs()
        self._consumers: dict[str, list[str]] = {}
        self._indexed = -1
        self._prepared: dict[str, tuple[tuple, tuple]] = {}
        self.checking_sources = False  # set while sources are evaluated before any task runs
        self.check_failures: list[str] = []  # the access check's messages for those sources
        self._planner: Planner | None = None
        self._prep: dict[str, Prepared] = {}  # key and what was learned making it, for the runs about to start
        self._clashed: set[str] = set()
        self._stale: set[str] = set()  # runs whose entry needs `local=` copies that aren't there
        self._warned: set[str] = set()  # tasks whose f-string warnings were shown
        self._local_warned: set[str] = set()  # the unmatched `local=` warnings shown, by text
        self._assumed: dict[str, bytes | None] = {}  # runs whose cached result a fan-out was expanded from

    @property
    def planner(self) -> Planner | None:
        """The planner of this graph, once the invocation has a file index (after `start`, or when `.zest/`
        exists)."""
        if self._planner is None and self.inv.index is None:
            self.inv.open_state()
        if self._planner is None and self.inv.index is not None:
            # Kept off the fast path (J45): planning (zest.state).
            from zest.session.planning import Planner

            self._planner = Planner(self.inv, self.graph, self.inv.index)
        return self._planner

    def prepare(self) -> None:
        """Convert and pickle the values of every run that is known, so that anything that can be refused is
        refused before the first run starts."""
        # Kept off the fast path (J45): planning (zest.state).
        from zest.session.planning import check_encodable

        for run_id in self.graph.order:
            self._values(run_id)
            spec = self.specs[self.graph.runs[run_id].task]
            if self._cacheable(spec):
                check_encodable(spec, self.graph.runs[run_id])

    def _values(self, run_id: str) -> tuple[tuple, tuple]:
        """The converted values and pass-through arguments of a run, as a work item carries them."""
        # Kept off the fast path (J45): pickle.
        import pickle

        if run_id in self._prepared:
            return self._prepared[run_id]
        inv = self.inv
        assert inv.callbacks is not None
        table = inv.callbacks.values
        run = self.graph.runs[run_id]
        spec = self.specs[run.task]
        found = []
        for name, enc in run.own:
            value = table.python(enc)
            if value is NO_VALUE:
                continue
            payload = inv.pickled(value, enc)
            if payload is not None:
                found.append((name, payload, None))
                continue
            text = self.graph.given.get((run.task, name))
            origin = table.default_slot(enc)
            fixed = {}
            if text is None and origin is not None and origin[0].fixed == Origin.LINKED:
                fixed = {name: origin[0].default}
            found.append(inv.again_entry(name, text, fixed, spec.name))
        args = ()
        if inv.args.passthrough and any(s.role == ir.Role.ARGS for s in spec.params):
            texts = tuple(inv.args.passthrough)
            args = tuple(pickle.dumps(a) for a in inv.callbacks.passthrough(run.task, texts))
        self._prepared[run_id] = (tuple(found), args)
        return self._prepared[run_id]

    def item(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope]) -> WorkItem:
        # Kept off the fast path (J45): pickle.
        import pickle

        # Kept off the fast path (J45): zest.exec and zest.state.
        from zest.exec import protocol
        from zest.state import history, layout

        inv = self.inv
        assert inv.layout is not None and inv.id is not None and inv.callbacks is not None
        run = self.graph.runs[run_id]
        spec = self.specs[run.task]
        loaded = inv.loaded(spec.locator.zestfile)
        layout.store_snapshot(inv.layout, loaded.digest, loaded.source)
        snapshot = protocol.Snapshot(loaded.module_name, loaded.path, loaded.digest)
        python = inv.callbacks.values.python
        values, args = self._values(run_id)
        inputs = {}
        for edge in self.graph.edges[run_id]:
            if edge.param is None:
                continue
            if edge.swept:
                pairs = tuple(
                    (tuple(python(e) for e in point), results[p].value)
                    for p, point in zip(edge.producers, edge.points, strict=True)
                )
                inputs[edge.param] = ("many", edge.swept, pairs)
            else:
                inputs[edge.param] = ("one", results[edge.producers[0]].value)
        outs, creates, keyed = self._outputs(run_id)
        scratch = tuple(s.name for s in spec.params if s.role == ir.Role.SCRATCH)
        prep = self._prep.pop(run_id, None)
        self._warn_fstrings(spec)
        extra: dict = {}
        if prep is not None:
            for digest, data in prep.listings.items():
                history.store_listing(inv.layout, digest, data)
            extra = {
                "cached": True,
                "replace": inv.rerun_for(spec) or run_id in self._stale,
                "key": prep.key.hex(),
                "components": tuple(sorted(prep.components.items())),
                "listings": tuple(prep.listings),
                "watch_files": prep.watch_files,
                "watch_dirs": prep.watch_dirs,
                "watch_locations": prep.watch_locations,
                "skip": prep.skip,
            }
        if spec.kind != ir.Kind.SOURCE:
            extra["assignment"] = keys.assignment_digest(run.assignment, run.keyed)
            extra["values_text"] = tuple((n, e.text) for n, e in run.assignment if n in run.keyed)
        return protocol.WorkItem(
            invocation=inv.id,
            run=run_id,
            task=protocol.TaskRef(spec.full_path, spec.locator, (snapshot,)),
            log=os.path.join(inv.layout.run_dir(inv.id), f"{run_id}.log"),
            values=values,
            args=args,
            outs=outs,
            inputs=pickle.dumps(inputs),
            scratch=scratch,
            creates=creates,
            keyed=keyed,
            scratch_dir=os.path.abspath(os.environ["ZEST_SCRATCH_DIR"]) if os.environ.get("ZEST_SCRATCH_DIR") else None,
            fingerprint=bool(spec.outputs.fingerprint),
            local=tuple(spec.outputs.local),
            snapshots=(loaded.digest,),
            **extra,
        )

    def _outputs(self, run_id: str) -> tuple[tuple, tuple, tuple]:
        """The output directories of a run as (name, path), its `@creates` as (template, path), and the values
        behind the hash of each location."""
        inv = self.inv
        run = self.graph.runs[run_id]
        spec = self.specs[run.task]
        outs = tuple((s.name, inv.run_location(self.graph, run_id)) for s in spec.params if s.role == ir.Role.OUT)
        made = inv.run_paths(self.graph, [run_id], False)[0].writes if spec.kind != ir.Kind.SOURCE else ()
        creates = tuple(
            (template, w.path)
            for template, w in zip(
                spec.outputs.creates, (w for w in made if w.kind == ir.WriteKind.CREATES), strict=True
            )
        )
        out_template = next(
            (s.default.text for s in spec.params if s.role == ir.Role.OUT and s.default is not None), None
        )
        keyed = tuple(
            (path, _values_behind(run, template))
            for template, path in [(out_template, p) for _, p in outs] + list(creates)
        )
        return outs, creates, keyed

    def _warn_clashes(self, spec: TaskSpec, keyed: tuple, read: dict) -> None:
        """Warn once for each output location whose manifest, in `read` by location, was written for other values
        than this run's: two sets of values share one location's hash (wiki Architecture §6)."""
        # Kept off the fast path (J45): zest.state.
        from zest.state import manifests

        inv = self.inv
        for location, behind in keyed:
            if location in self._clashed or not manifests.clashes(read.get(location), behind):
                continue
            self._clashed.add(location)
            inv.console.warning(
                f"`{spec.name}` uses `{_relative(location, inv.cwd)}`, which was last written for different "
                "values, so two sets of values share one location (a hash clash)\n"
                "name the values that tell the runs apart in the output directory template"
            )

    def _warn_fstrings(self, spec: TaskSpec) -> None:
        """Warn once for each task that runs code passing an f-string with values to `sh` (wiki Architecture §2)."""
        if spec.id in self._warned or self.planner is None:
            return
        self._warned.add(spec.id)
        for path, line in self.planner.code_info(spec).fstrings:
            where = f"{_relative(path, self.inv.cwd)}:{line}"
            self.inv.console.warning(
                f"`{spec.name}` runs code that passes an f-string with values in it to `sh` ({where}). "
                'The values aren\'t quoted; use a t-string instead, as in sh(t"tool {value}")'
            )

    def cached(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope]) -> ResultEnvelope | Restoration | None:
        """Decide the run just before it would start (wiki Architecture §5). Returns the envelope of a run that is
        up to date, a function that restores the run's outputs and then returns its envelope (None when the entry
        can't be used), or None when the run has to run. `finished` prints the "restored" line."""
        # Kept off the fast path (J45): zest.state.
        from zest.state import entries, manifests, restore

        inv = self.inv
        if self.planner is None:
            return None
        assert inv.layout is not None
        run = self.graph.runs[run_id]
        spec = self.specs[run.task]
        flags = spec.flags
        rerun = inv.rerun_for(spec)
        prep = self.planner.prepare(run_id, results) if self._cacheable(spec) else None
        header = None
        states: tuple[str, ...] = ()
        outs, creates, keyed = self._outputs(run_id)
        locations = [p for _, p in outs] + [p for _, p in creates]
        read = {location: manifests.read(inv.layout, location) for location in locations}
        self._warn_clashes(spec, keyed, read)
        if prep is not None:
            self._prep[run_id] = prep
            if not rerun:
                header, states = self.planner.entry_facts(spec, prep.key, locations, keyed, read=read)
        facts = decide.RunFacts(
            kind=spec.kind,
            flags=flags,
            rerun=rerun,
            key=prep.key if prep is not None else None,
            entry=header,
            locations=states,
            modifies=True if spec.outputs.modifies else None,
        )
        decision = decide.action_for(facts)
        if decision.action not in (decide.Action.UP_TO_DATE, decide.Action.RESTORE) or prep is None or header is None:
            return None
        key = prep.key.hex()
        name = entries.entry_id(spec.id, key)
        entry = entries.read(inv.layout, spec.id, key, with_data=False)
        if entry is None:
            return None
        if decision.action == decide.Action.UP_TO_DATE:
            if not restore.local_intact(entry, inv.index):
                self._stale.add(run_id)
                return None
            entries.touch(inv.layout, spec.id, key)
            self._prep.pop(run_id, None)
            return self._cached_envelope(run_id, entry, name)

        def restoring() -> ResultEnvelope | None:
            """Put the entry's outputs in place. None when the entry can't be used: it was evicted meanwhile or
            the `local=` copies it needs aren't there."""
            assert inv.layout is not None
            stored = entries.read(inv.layout, spec.id, key, with_data=True)
            if stored is None:
                return None
            if not restore.local_intact(stored, inv.index):
                self._stale.add(run_id)
                return None
            try:
                restore.restore(
                    inv.layout, stored, run_id, name, dict(keyed), inv.index, force=bool(inv.args.flag("force"))
                )
            except entries.EntryGone:
                return None
            except restore.RestoreBlocked as e:
                raise UsageError(_blocked_message(spec.name, e.paths, inv.cwd)) from e
            except OSError as e:
                raise UsageError(
                    f"`{spec.name}` couldn't be restored from the cache: "
                    f"{f'{e.strerror}: {e.filename}' if e.strerror and e.filename else e}\n"
                    "free the file it names, or run the task again with `--rerun`"
                ) from e
            entries.touch(inv.layout, spec.id, key)
            self._prep.pop(run_id, None)
            return self._cached_envelope(run_id, stored, name)

        return restoring

    def _cached_envelope(self, run_id: str, entry: Entry, name: str) -> ResultEnvelope:
        """The envelope of a run whose outputs came from the entry `name`, which is up to date or was restored."""
        # Kept off the fast path (J45): zest.exec.
        from zest.exec import protocol

        return protocol.ResultEnvelope(
            run=run_id,
            status=protocol.Status.OK,
            value=entry.value,
            result_digest=entry.header.result,
            paths=entry.paths,
            restored=True,
            entry=name,
            started=entry.header.started,
            duration=entry.header.duration,
        )

    def known_result(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope]) -> ResultEnvelope | None:
        """The result of a cached run that needs nothing but the sources in `results`, when an entry for its key
        exists, so that a fan-out over it can be expanded before anything runs. None when it isn't known."""
        # Kept off the fast path (J45): zest.exec and zest.state.
        from zest.exec import protocol
        from zest.state import entries, facts

        inv = self.inv
        planner = self.planner
        spec = self.specs[self.graph.runs[run_id].task]
        if planner is None or inv.layout is None or not self._cacheable(spec) or inv.rerun_for(spec):
            return None
        for edge in self.graph.edges.get(run_id, ()):
            if edge.node is not None or any(
                p not in results or results[p].status != protocol.Status.OK for p in edge.producers
            ):
                return None
        prep = planner.prepare(run_id, results)
        _, _, keyed = self._outputs(run_id)
        key = prep.key.hex()
        header = facts.lookup(inv.layout, spec.id, spec.full_path, key, keyed)
        entry = entries.read(inv.layout, spec.id, key, with_data=False) if header is not None else None
        if header is None or entry is None:
            return None
        return protocol.ResultEnvelope(
            run=run_id,
            status=protocol.Status.OK,
            value=entry.value,
            result_digest=header.result,
            paths=entry.paths,
            restored=True,
            entry=entries.entry_id(spec.id, key),
            started=header.started,
        )

    def assume(self, results: dict) -> None:
        """Remember the results a fan-out was expanded from, so that a run that ends with another result is
        noticed."""
        self._assumed.update({run_id: env.result_digest for run_id, env in results.items()})

    @staticmethod
    def _cacheable(spec: TaskSpec) -> bool:
        """Whether a run of the task has a cache key and an entry."""
        flags = spec.flags
        return bool(
            spec.kind != ir.Kind.SOURCE
            and flags & ir.Flag.CACHED
            and not flags & (ir.Flag.ALWAYS | ir.Flag.INTERACTIVE)
            and not spec.outputs.modifies
        )

    def finished(self, run_id: RunId, envelope: ResultEnvelope) -> None:
        """A run finished, by running or by being restored: take what it learned about files, count what it
        stored, and drop the memo of content that its writes may have changed."""
        # Kept off the fast path (J45): zest.exec.
        from zest.exec import protocol

        inv = self.inv
        if inv.index is not None and envelope.outputs:
            inv.index.merge(envelope.outputs)
        if envelope.restored and envelope.status == protocol.Status.OK and envelope.entry:
            made = self.graph.runs[run_id]
            inv.used.append((envelope.entry, envelope.duration))
            inv.console.restored(_run_label(self.specs[made.task].name, made.own), envelope.started, envelope.duration)
        if envelope.stored and envelope.entry:
            inv.stored.append((envelope.entry, envelope.size))
        if self.planner is not None:
            self.planner.forget(run_id)
        assumed = self._assumed.pop(run_id, None)
        if assumed is not None and envelope.status == protocol.Status.OK and envelope.result_digest != assumed:
            name = self.specs[self.graph.runs[run_id].task].name
            raise UsageError(
                f"the result of `{name}` is not the one its fan-out was planned from, because its inputs changed "
                "while zest was working\nrun zest again"
            )

    def check_added(self, runs: Sequence[RunId]) -> str | None:
        """The error for runs that expansion added, checked against everything in the graph, or None. Runs
        that fail the check aren't kept in the set of writes and reads."""
        access = self.inv._access
        if access is None:
            return None
        try:
            paths = self.inv.run_paths(self.graph, runs)
        except ZestError as e:
            return str(e)
        errors = check_access(self.graph, paths, access)
        errors += self.inv._static_errors(self.graph, runs, paths)
        if errors:
            access.forget(runs)
            return format_errors(errors)
        return None

    def check_source(self, run_id: RunId, envelope: ResultEnvelope) -> str | None:
        """The error for a source that finished and lists a path another run writes without being ordered
        against it, or None."""
        errors = self.inv._source_errors(run_id, envelope)
        return format_errors(errors) if errors else None

    def fan_out(self, node: Deferred, results: Mapping[RunId, ResultEnvelope]) -> dict[str, list[Encoded]]:
        inv = self.inv
        assert inv.callbacks is not None
        found = {}
        for param, producer in node.awaiting:
            made = self.specs[self.graph.runs[producer].task]
            kind = "source" if made.kind == ir.Kind.SOURCE else "task"
            got = inv.callbacks.result_values(results[producer].value, self.specs[node.task].name, made.name, kind)
            if not isinstance(got, list):
                raise UsageError(got.message)
            found[param] = got
        return found

    def record(self, record: LogRecord) -> None:
        """Show a log record. A task's warning about `local=` patterns that match nothing is shown once, however
        many runs of the task give it."""
        # Kept off the fast path (J45): zest.exec and zest.state.
        from zest.exec import protocol
        from zest.state import logs

        if record.kind == logs.LogKind.WARNING:
            text = record.data.decode(errors="replace")
            if protocol.UNMATCHED_LOCAL in text:
                if text in self._local_warned:
                    return
                self._local_warned.add(text)
        self.inv.console.record(record)

    def failed(self, run_id: RunId, error: ErrorInfo) -> None:
        """Report a failed run: the chain from the first requested task that needs it and the rerun command,
        then the other requested tasks that couldn't run."""
        inv = self.inv
        if self.checking_sources and error.type == "CheckFailed":
            self.check_failures.append(error.message)
            return
        inv.mark_failed()
        chains = self._chains(run_id)
        first, *rest = chains
        failed_run = self.graph.runs[run_id]
        spec = self.specs[failed_run.task]
        given = tuple(f"{name}={enc.text}" for name, enc in failed_run.own)
        label = spec.name + (f" ({' '.join(given)})" if given else "")
        inv.console.failure(self._text(first, label), error, self._again(run_id))
        for chain in rest[:_NOT_RUN_SHOWN]:
            inv.console.not_run(self._text(chain, label))
        if len(rest) > _NOT_RUN_SHOWN:
            inv.console.not_run(f"{len(rest) - _NOT_RUN_SHOWN} more")

    def _text(self, chain: list[str], label: str) -> str:
        names = [self.specs[self.graph.runs[r].task].name for r in chain[:-1]]
        return " → ".join([*names, label])

    def _index(self) -> dict[str, list[str]]:
        """The runs that consume each run's result."""
        if self._indexed != len(self.graph.runs):
            self._consumers = {}
            for consumer, edges in self.graph.edges.items():
                for edge in edges:
                    for producer in edge.producers:
                        self._consumers.setdefault(producer, []).append(consumer)
            self._indexed = len(self.graph.runs)
        return self._consumers

    def _chains(self, run_id: str) -> list[list[str]]:
        """For each requested run that needs `run_id` (or is it), the runs from it down to `run_id`."""
        consumers = self._index()
        toward: dict[str, str | None] = {run_id: None}
        todo = [run_id]
        while todo:
            current = todo.pop(0)
            for consumer in consumers.get(current, ()):
                if consumer not in toward:
                    toward[consumer] = current
                    todo.append(consumer)
        chains = []
        for requested in self.graph.requested:
            if requested in toward:
                chain = [requested]
                step = toward[requested]
                while step is not None:
                    chain.append(step)
                    step = toward[step]
                chains.append(chain)
        return chains or [[run_id]]

    # the command that runs a failed run again -------------------------------------------------------------

    def _closure(self, run_id: str) -> list[str]:
        """The run and everything it waits for, nearest first, each once."""
        found = [run_id]
        for known in found:
            for edge in self.graph.edges.get(known, ()):
                found.extend(p for p in edge.producers if p not in found)
        return found

    def _linked(self, run_id: str) -> set[str]:
        """The names of the parameters of a run that a link fixes or sweeps."""
        names: set[str] = set()
        for consumer in self._index().get(run_id, ()):
            links = self.specs[self.graph.runs[consumer].task].links
            for link, edge in zip(links, self.graph.edges[consumer], strict=True):
                if run_id in edge.producers:
                    names |= {n for n, _ in link.fixed} | {e.param for e in link.each}
        return names

    def _from_command_line(self, run_id: str, linked: set[str]) -> dict[str, str]:
        """The parameters of a run that take their value from the command line, with the text they were given."""
        spec = self.specs[self.graph.runs[run_id].task]
        found = {}
        for name, _ in self.graph.runs[run_id].own:
            slot = next((s for s in spec.params if s.name == name), None)
            if slot is None or not slot.settable or name in linked:
                continue
            text = self.graph.given.get((self.graph.runs[run_id].task, name))
            if text is not None:
                found[name] = text
        return found

    def _again(self, run_id: str) -> str:
        """The command that reruns a failed run: the task as typed for a requested run, else the task itself
        with its values. When a value fixed by a link can't be written on the command line, the command is the
        one for the task that links it."""
        inv = self.inv
        run = self.graph.runs[run_id]
        spec = self.specs[run.task]
        if run_id in self.graph.requested:
            return self._rerun_requested(run_id)
        if not spec.named:
            return self._again(self._index()[run_id][0])  # a source or task that can't be run by name
        linked = self._linked(run_id)
        if linked:
            assert inv.callbacks is not None
            slots = inv.callbacks.slots[run.task]
            directory = inv.loaded(spec.locator.zestfile).directory
            for name, enc in run.own:
                slot = slots.get(name)
                if (
                    name in linked
                    and slot is not None
                    and slot.role in (ir.Role.VALUE, ir.Role.INTERACTIVE)
                    and not values.reads_back_text(slot, enc, directory, spec.name, inv.cwd)
                ):
                    return self._again(self._index()[run_id][0])
        taken = self._from_command_line(run_id, linked)
        given = tuple(f"{name}={taken.get(name, enc.text)}" for name, enc in run.own if name in taken or name in linked)
        return inv.rerun_command(inv.typed_name(spec), given)

    def _rerun_requested(self, run_id: str) -> str:
        """The command that runs a requested task again: the task as it was typed, and the `key=value` pairs
        and `--` arguments that some run it needs takes."""
        inv = self.inv
        closure = self._closure(run_id)
        owners = [
            (
                self.specs[self.graph.runs[r].task],
                self._from_command_line(r, self._linked(r)),
            )
            for r in closure
        ]

        def taken(key: str, text: str) -> bool:
            owner, dot, name = key.rpartition(".")
            return any(found.get(name) == text and (not dot or spec.name == owner) for spec, found in owners)

        given = tuple(f"{key}={text}" for key, text in self.graph.raw.items() if taken(key, text))
        passthrough = any(s.role == ir.Role.ARGS for spec, _ in owners for s in spec.params)
        run = self.graph.runs[run_id]
        typed = self.typed.get(run.task) or inv.typed_name(self.specs[run.task])
        return inv.rerun_command(typed, given, passthrough)


def run_id(spec: TaskSpec, resolved: values.Resolved) -> str:
    """The id of a run: its task and each of its parameter values, framed with the parameter's name. The
    pass-through arguments aren't part of it. A `bind` alias with the same values as its original is the same
    run."""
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
    text = f"unknown task `{name}`"
    close = difflib.get_close_matches(name, list(specs), n=1)
    if close:
        return f"{text}. Did you mean `{close[0]}`?"
    return f"{text}\nrun `zest` to list the tasks"
