"""Expands the requested tasks into a graph of runs, evaluates sources and checks the graph.

See wiki Architecture §1, *Lifecycle of an invocation*.

`expand` gives the declared shape of tasks, for `--help`. `expand_graph` gives the graph of runs. Evaluating a
source needs worker processes, so a `SourceEvaluator` that the caller supplies does it, and this module doesn't
import the executor or the state layer. `Growth` answers the scheduler when a fan-out adds runs to the graph
while it executes.
"""

import os
from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, NamedTuple, Protocol

from zest.core import ir, locations
from zest.core.check import AccessSet, Reader, RunPaths, check, check_access, format_errors, static_source_conflict
from zest.core.encoding import Encoded, NotEncodable, encode, paths_in
from zest.core.errors import CheckError, RunFailed, UsageError, ZestError
from zest.core.expand import Awaiting, Expander
from zest.core.graph import Deferred, Graph
from zest.core.ir import RunId, TaskSpec, Write
from zest.core.resources import Offer
from zest.frontend import globbing, loader, types, values
from zest.frontend.declarations import ChooseDecl, EachDecl, Needs, TaskDecl
from zest.session.demands import Demands, describe, describe_unfilled
from zest.session.loading import Zestfiles
from zest.session.ports import CommandLine, Terminal

if TYPE_CHECKING:
    # Annotation-only imports of modules kept off the fast path (J45).
    from zest.exec.protocol import ResultEnvelope


class Evaluate(StrEnum):
    """Which sources `expand_graph` evaluates while it builds the graph."""

    NONE = "none"
    """No source."""
    SWEEPS = "sweeps"
    """The sources a requested run sweeps one of its own parameters over."""
    ALL = "all"
    """Every source that needs no task, and then the fan-outs that wait for them."""


def closure(after: list[list[int]], index: int) -> list[int]:
    """Run `index` and everything it waits for, nearest first, each once.

    Args:
        after: For each run of a `Plan`, the runs it waits for.
        index: The run to start from.

    Returns:
        The run and everything it waits for, directly or not.
    """
    found = [index]
    for known in found:
        found.extend(i for i in after[known] if i not in found)
    return found


class Plan:
    """The declared shape of the requested tasks: the runs in the order they can run, dependencies first.

    `requests[i]` is a run, `links[i]` maps each of its `needs` parameters to the run that provides it, `after[i]`
    lists every run it waits for, and `roots` are the runs the command line asked for, in order.
    """

    __slots__ = ("after", "links", "requests", "roots")

    def __init__(self) -> None:
        """Start with no runs."""
        self.requests: list[values.Request] = []
        self.links: list[dict[str, int]] = []
        self.after: list[list[int]] = []
        self.roots: list[int] = []

    def closure(self, index: int) -> list[int]:
        """Run `index` and everything it waits for, nearest first, each once.

        Args:
            index: The run to start from.

        Returns:
            The run and everything it waits for, directly or not.
        """
        return closure(self.after, index)


class Evaluation:
    """What evaluating sources while the graph is built leaves behind."""

    def __init__(self) -> None:
        """Start with nothing evaluated."""
        self.results: dict[RunId, ResultEnvelope] = {}
        """The envelope of each source run that finished, failed or not."""
        self.unusable: set[RunId] = set()
        """Source runs that failed or couldn't run."""
        self.dropped: list[tuple[str, str]] = []
        """Requested tasks left out under `--keep-going`, as (task, name of the source whose failure stopped
        it)."""
        self.unknown: list[tuple[str, str]] = []
        """Requested tasks `--where` leaves out, as (task, name of the run they sweep over), because the points
        of the sweep aren't known until that run has finished."""


class SweepNeedsTask(UsageError):
    """A task sweeps one of its own parameters over a run that needs a task, so its points can't be known yet.

    Attributes:
        producer: The name of the source or task the sweep is over.
    """

    def __init__(self, message: str, producer: str) -> None:
        """Describe the sweep.

        Args:
            message: What the user is told.
            producer: The name of the source or task the sweep is over.
        """
        super().__init__(message)
        self.producer = producer


class Outcome:
    """Whether a task or source has failed in the invocation, which decides its exit code."""

    def __init__(self) -> None:
        """Start with nothing failed."""
        self.failed = False
        """Whether a task or source has failed."""


class SourceEvaluator(Protocol):
    """Evaluates sources on local workers while the graph is built."""

    def sweep(self, expander: Expander, waiting: Awaiting, typed: Mapping[str, str], evaluation: Evaluation) -> bool:
        """Evaluate the source a task sweeps one of its own parameters over.

        Gives its values to the expander.

        Args:
            expander: The expander that is waiting for the source.
            waiting: Which run waits for which source.
            typed: The requested tasks as typed, by task key.
            evaluation: Where the evaluated results are kept.

        Returns:
            False when the source fails, after reporting it.

        Raises:
            SweepNeedsTask: The source needs a task, which hasn't run.
            UsageError: The source's result can't be swept over.
        """
        ...

    def evaluate(
        self, expander: Expander, graph: Graph, typed: Mapping[str, str], evaluation: Evaluation, growth: Growth
    ) -> None:
        """Evaluate every source that needs no task and expand the fan-outs that wait for them.

        A source that fails, or whose result can't be fanned out over, is reported. Without `--keep-going` the
        step stops there.

        Args:
            expander: The expander of the graph.
            graph: The graph, which grows as fan-outs expand.
            typed: The requested tasks as typed, by task key.
            evaluation: Where the evaluated results are kept.
            growth: Checks the runs a fan-out adds.

        Raises:
            CheckError: A source or an added run breaks an output or read check.
        """
        ...


class Built(NamedTuple):
    """A graph of runs with what building it left behind.

    The graph has passed the check of what its runs write and read. It has passed the structural check too,
    except when a source failed and `--keep-going` isn't given: then `expand_graph` returns before that check.
    """

    expander: Expander
    graph: Graph
    wanted: list[tuple[str, TaskSpec]]
    """The requested tasks as typed."""
    typed: dict[str, str]
    """The requested tasks as typed, by task key."""
    evaluation: Evaluation
    growth: Growth
    """The access checks of the graph, which the scheduler uses when a fan-out adds runs."""


class _StaticSource(NamedTuple):
    """What a static source lists, for the check against writes."""

    covering: Callable[[str, bool], str | None]
    """`covering(path, directory)`, see `globbing.coverage`."""
    base: str
    """The directory its patterns start from."""


def label(name: str, own: Sequence[tuple[str, Encoded]]) -> str:
    """Describe a run for an error message: its task and the first values it receives.

    Args:
        name: The task's name.
        own: The values the run receives.

    Returns:
        The name, followed by up to four `name=value` pairs and an ellipsis for the rest.
    """
    shown = [f"{n}={e.text}" for n, e in own][:4]
    if len(own) > 4:
        shown.append("\u2026")
    return f"{name} ({' '.join(shown)})" if shown else name


def expand(zestfiles: Zestfiles, specs: list[TaskSpec]) -> Plan:
    """Expand the requested tasks and what they `needs` into requests, each run once, dependencies before dependants.

    This is the declared shape of the tasks, for `--help`: it doesn't sweep values or pick the branch of a
    `choose`, so every branch is a dependency.

    Args:
        zestfiles: The loaded Zestfiles.
        specs: The requested tasks.

    Returns:
        The plan.

    Raises:
        UsageError: A task depends on itself, or a `needs` names a task that isn't loaded.
    """
    plan = Plan()
    index: dict = {}
    visiting: set = set()

    callbacks = zestfiles.callbacks
    every = zestfiles.specs
    by_decl: dict[int, TaskSpec] = {}
    for key, (_, known) in callbacks.tasks.items():
        by_decl.setdefault(id(known), every[key])

    def spec_of(target: object) -> TaskSpec:
        """Find the spec of the task a `needs` names.

        Args:
            target: The task object a Zestfile gave to `needs`.

        Returns:
            The task's spec.

        Raises:
            UsageError: The object isn't a task of the Zestfiles in this invocation.
        """
        if id(target) in by_decl:
            return by_decl[id(target)]
        raise UsageError(f"`needs({target!r})` doesn't name a task of the Zestfiles in this invocation")

    def add(spec: TaskSpec, fixed: dict) -> int:
        """Add a request for a task, or find the one already added.

        Args:
            spec: The task.
            fixed: The values a link fixes, by parameter name.

        Returns:
            The request's index in the plan.

        Raises:
            UsageError: The task depends on itself.
        """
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
            """List the runs a link depends on.

            Those are its target or every branch of a choice, and the tasks `each` takes its values from.

            Args:
                link: The dependency.

            Returns:
                The request index of each task the link depends on.
            """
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


def resolve(
    plan: Plan, zestfiles: Zestfiles, args: CommandLine, console: Terminal, allow_missing: bool = False
) -> list[values.Resolved]:
    """Convert the command-line values for every run of a plan.

    Args:
        plan: The declared shape of the requested tasks.
        zestfiles: The loaded Zestfiles.
        args: The parsed command line.
        console: Where warnings go.
        allow_missing: Leave a required parameter without a value instead of refusing it, as `--help` does.

    Returns:
        One resolved run for each run of `plan`.

    Raises:
        UsageError: A value can't be converted or no task takes it, before any task runs.
    """
    return values.resolve(
        plan.requests,
        args.values,
        args.passthrough,
        zestfiles.project.cwd,
        preset=values.chosen_preset(args.value("preset") or "", zestfiles.files.values()),
        allow_missing=allow_missing,
        warn=console.warning,
    )


def expand_graph(
    zestfiles: Zestfiles,
    args: CommandLine,
    console: Terminal,
    outcome: Outcome,
    evaluate: Evaluate,
    evaluator: Callable[[], SourceEvaluator],
    offers: Sequence[Offer] = (),
    keep: Callable[[Graph], Sequence[RunId]] | None = None,
) -> Built:
    """Expand the requested tasks into a graph of runs, evaluating sources, and check it.

    `evaluate` says which sources are evaluated, on local workers, while the graph is built (wiki
    Architecture §1, *Lifecycle of an invocation*).

    Without `--keep-going`, a source that fails is reported and `outcome.failed` is set. The graph is then returned
    after the check of what its runs write and read, but before the structural check.

    Args:
        zestfiles: The loaded Zestfiles.
        args: The parsed command line.
        console: Where warnings and the tasks that couldn't be expanded are shown.
        outcome: Set to failed when a source fails.
        evaluate: Which sources to evaluate.
        evaluator: Gives the object that evaluates sources. It is called only when a source has to be
            evaluated.
        offers: What each executor in use can give. When there are some, a run that uses more of a resource than
            a pool or every executor can give is an error. A command that doesn't run tasks gives none.
        keep: Chooses which of the expanded runs are the requested ones, from the graph after expansion. The graph
            then holds only those runs and what they need, and the checks apply to that graph. Without it, the
            runs of the requested tasks are the requested runs.

    Returns:
        The built graph.

    Raises:
        UsageError: A value or a name that no task takes, or a sweep over a source that isn't evaluated. Under
            `--where`, a task that sweeps over a run that needs a task is left out instead, and listed in
            `Built.evaluation.unknown`.
        CheckError: A structural error in the graph, or a failed output or read check.
        RunFailed: A source that a sweep needs fails.
    """
    wanted = zestfiles.wanted(args.tasks)
    specs = zestfiles.specs
    typed = {spec.table_key: text for text, spec in wanted}
    expander = Expander(specs, dict(args.values), zestfiles.callbacks)
    requested = [spec.table_key for _, spec in wanted]
    keep_going = args.flag("keep_going")
    evaluation = Evaluation()
    while True:
        try:
            graph = expander(requested)
            break
        except Awaiting as waiting:
            if evaluate is Evaluate.NONE:
                raise UsageError(
                    f"`{waiting.task}` sweeps `{waiting.param}` over a source, which this command doesn't evaluate"
                ) from None
            try:
                swept = evaluator().sweep(expander, waiting, typed, evaluation)
            except SweepNeedsTask as e:
                if not args.flag("where") or waiting.requested is None:
                    raise
                # `--where` says which locations it can't give, and prints the others (J44).
                requested.remove(waiting.requested)
                evaluation.unknown.append((specs[waiting.requested].name, e.producer))
                continue
            if not swept:
                if not keep_going or waiting.requested not in requested:
                    raise RunFailed("a source that a sweep needs failed") from None
                requested.remove(waiting.requested)  # it can't expand: it isn't run, the others go on
                producer = specs[expander.graph.runs[waiting.producer].task]
                evaluation.dropped.append((specs[waiting.requested].name, producer.name))
                if not args.flag("plan"):
                    console.not_run(typed[waiting.requested])
    if keep is not None:
        expander.restrict(graph, keep(graph))
    growth = Growth(zestfiles, graph, offers)
    growth.check_graph(evaluation.results)
    built = Built(expander, graph, wanted, typed, evaluation, growth)
    if evaluate is Evaluate.ALL:
        evaluator().evaluate(expander, graph, typed, evaluation, growth)
        if outcome.failed and not keep_going:
            return built
    used = [specs[run.task] for run in graph.runs.values()]
    if args.passthrough and not any(s.role == ir.Role.ARGS for spec in used for s in spec.params):
        raise UsageError(
            "nothing in this invocation takes arguments after `--`\n"
            "add a `*args` parameter to a task that should take them"
        )
    errors = check(graph, specs)
    if errors:
        raise errors[0]
    files = {spec.locator.zestfile: zestfiles.files[spec.locator.zestfile] for spec in used}
    values.warn_conflicts(files.values(), console.warning)
    return built


def run_location(zestfiles: Zestfiles, graph: Graph, run_id: RunId) -> str:
    """Find the absolute output directory of a run, from its parameter values alone.

    Args:
        zestfiles: The loaded Zestfiles.
        graph: The graph the run belongs to.
        run_id: The run.

    Returns:
        The directory the run's `Out` parameter points to.
    """
    run = graph.runs[run_id]
    spec = zestfiles.specs[run.task]
    directory = zestfiles.files[spec.locator.zestfile].directory
    task = spec.full_path.rpartition(":")[2]
    output_dir = locations.output_root(directory, zestfiles.project.root, zestfiles.settings.output_dir())
    template = next(
        (s.default.text for s in spec.params if s.role == ir.Role.OUT and s.default is not None),
        None,
    )
    if template is None:
        return locations.default_location(directory, task, run.location_hash, output_dir)
    return locations.run_location(directory, task, template, dict(run.assignment), run.keyed, output_dir)


def run_paths(zestfiles: Zestfiles, graph: Graph, run_ids: Sequence[RunId], reads: bool = True) -> list[RunPaths]:
    """Find what each of the runs writes and, when `reads`, the `Path` values it receives.

    A source writes nothing, and is left out when it receives no `Path`. A task that declares `@modifies`
    writes each file its patterns match now.

    Args:
        zestfiles: The loaded Zestfiles.
        graph: The graph the runs belong to.
        run_ids: The runs.
        reads: Whether to include the `Path` values each run receives.

    Returns:
        One `RunPaths` for each run that has writes or reads.

    Raises:
        UsageError: A `@creates` path or an output template names a value the task doesn't have.
    """
    found = []
    for run_id in run_ids:
        run = graph.runs[run_id]
        spec = zestfiles.specs[run.task]
        writes = []
        if spec.kind != ir.Kind.SOURCE:
            directory = zestfiles.files[spec.locator.zestfile].directory
            assignment = dict(run.assignment)
            if any(p.role == ir.Role.OUT for p in spec.params):
                template = spec.outputs.template
                hashed = template is None or "{hash}" in template
                writes.append(ir.Write(run_location(zestfiles, graph, run_id), ir.WriteKind.OUT, hashed))
            for template in spec.outputs.creates:
                rendered = locations.render_template(template, assignment, run.keyed)
                writes.append(ir.Write(locations.templated_location(directory, rendered), ir.WriteKind.CREATES))
            writes.extend(
                ir.Write(path, ir.WriteKind.MODIFIES)
                for path in globbing.files_matching(spec.outputs.modifies, directory)
            )
        read = [p for _, enc in run.own for p in paths_in(enc)] if reads else []
        if spec.kind == ir.Kind.SOURCE and not read:
            continue
        keyed = tuple((n, e.data) for n, e in run.assignment if n in run.keyed)
        found.append(
            RunPaths(
                run_id,
                label(spec.name, run.own),
                spec.name,
                run.task,
                tuple(writes),
                tuple(read),
                Reader.TASK,
                keyed,
            )
        )
    return found


def locations_of(zestfiles: Zestfiles, graph: Graph, spec: TaskSpec) -> list[str]:
    """Find the output directories and `@creates` paths of the requested runs of a task.

    Args:
        zestfiles: The loaded Zestfiles.
        graph: The graph the runs belong to.
        spec: The task.

    Returns:
        The locations, for each requested run of the task in order.
    """
    found = []
    for r in graph.requested:
        if graph.runs[r].task != spec.table_key:
            continue
        if any(p.role == ir.Role.OUT for p in spec.params):
            found.append(run_location(zestfiles, graph, r))
        found.extend(
            w.path for w in run_paths(zestfiles, graph, [r], False)[0].writes if w.kind == ir.WriteKind.CREATES
        )
    return found


class FanOut:
    """Gives the scheduler the values of a fan-out from the results it waits for."""

    def __init__(self, zestfiles: Zestfiles, graph: Graph) -> None:
        """Prepare to give the values of the fan-outs of a graph.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph; runs that fan-outs add later are included.
        """
        self.zestfiles = zestfiles
        self.graph = graph

    def fan_out(self, node: Deferred, results: Mapping[RunId, ResultEnvelope]) -> dict[str, list[Encoded]]:
        """Find the values of each awaited parameter of a deferred node, from its producers' results.

        Args:
            node: The deferred fan-out.
            results: The envelope of each finished run, which holds the producers'.

        Returns:
            The values to sweep, by parameter.

        Raises:
            UsageError: A result isn't a list of values.
        """
        specs = self.zestfiles.specs
        found = {}
        for param, producer in node.awaiting:
            made = specs[self.graph.runs[producer].task]
            kind = "source" if made.kind == ir.Kind.SOURCE else "task"
            got = self.zestfiles.callbacks.result_values(
                results[producer].value, specs[node.task].name, made.name, kind
            )
            if not isinstance(got, list):
                raise UsageError(got.message)
            found[param] = got
        return found

    def check_added(self, runs: Sequence[RunId]) -> str | None:
        """Check the runs that a fan-out added to the graph.

        Args:
            runs: The runs the fan-out added.

        Returns:
            None, because nothing is checked before the graph has been checked.
        """
        return None

    def check_source(self, run_id: RunId, envelope: ResultEnvelope) -> str | None:
        """Check a source that finished for a path it lists that another run writes.

        Args:
            run_id: The source run.
            envelope: Its result.

        Returns:
            None, because nothing is checked before the graph has been checked.
        """
        return None


class Growth(FanOut):
    """Checks the writes and reads of every run in the graph, and of the runs a fan-out adds to it.

    It gives the scheduler the graph growth interface (wiki Architecture §7, *Scheduler*).
    """

    def __init__(self, zestfiles: Zestfiles, graph: Graph, offers: Sequence[Offer] = ()) -> None:
        """Prepare to check the runs of a graph.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph; runs that fan-outs add later are checked as they are added.
            offers: What each executor in use can give, which a run's resources are checked against. Without any,
                resources aren't checked.
        """
        super().__init__(zestfiles, graph)
        self.offers = offers
        self.demands = Demands(zestfiles, graph)
        self.access = AccessSet(graph)
        self._written: list[tuple[RunPaths, Write]] = []  # every write of a run that passed the access check
        self._static: dict[str, tuple[RunPaths, _StaticSource]] = {}  # static source runs: label, what they list

    def check_graph(self, evaluated: Mapping[RunId, ResultEnvelope]) -> None:
        """Check the writes and the `Path` reads of every run in the graph, before anything runs.

        Args:
            evaluated: The envelopes of the sources evaluated so far. The paths they return count as reads.

        Raises:
            CheckError: Two runs write the same place, one reads what another writes without being ordered, or
                a static source covers a path a task writes.
        """
        runs = run_paths(self.zestfiles, self.graph, self.graph.order)
        errors = check_access(self.graph, runs, self.access)
        errors += self._static_errors(self.graph.order, runs)
        for run_id, envelope in evaluated.items():
            errors += self._source_errors(run_id, envelope)
        errors += self._resource_errors(self.graph.order)
        if errors:
            raise CheckError(format_errors(errors))

    def check_added(self, runs: Sequence[RunId]) -> str | None:
        """Check the runs that expansion added against everything in the graph.

        Runs that fail the check aren't kept in the set of writes and reads.

        Args:
            runs: The runs the fan-out added.

        Returns:
            The error text, or None when the runs pass.
        """
        try:
            paths = run_paths(self.zestfiles, self.graph, runs)
        except ZestError as e:
            return str(e)
        errors = check_access(self.graph, paths, self.access)
        errors += self._static_errors(runs, paths)
        try:
            errors += self._resource_errors(runs)
        except (UsageError, CheckError) as e:
            return str(e)
        if errors:
            self.access.forget(runs)
            return format_errors(errors)
        return None

    def check_source(self, run_id: RunId, envelope: ResultEnvelope) -> str | None:
        """Find the error for a source that lists a path another run writes, with nothing ordering them.

        Args:
            run_id: The source run.
            envelope: Its result.

        Returns:
            The error text, or None.
        """
        errors = self._source_errors(run_id, envelope)
        return format_errors(errors) if errors else None

    def _resource_errors(self, run_ids: Sequence[RunId]) -> list[CheckError]:
        """Find the errors for runs that use more of a resource than a pool or every executor can give.

        A run whose executor's command template has a placeholder for a resource the run doesn't use is an error too.

        Args:
            run_ids: The runs to check.

        Returns:
            One error for each such run.

        Raises:
            UsageError: A function that gives an amount fails, or a setting or `@runs_on` names an executor that
                isn't declared.
            CheckError: A required task has none of its executors in use.
        """
        if not self.offers:
            return []
        specs = self.zestfiles.specs
        errors = []
        for run_id, unmet in self.demands.unmet(run_ids, self.offers):
            run = self.graph.runs[run_id]
            errors.append(CheckError(describe(unmet, label(specs[run.task].name, run.own))))
        for run_id, unfilled in self.demands.unfilled(run_ids, self.offers):
            run = self.graph.runs[run_id]
            errors.append(CheckError(describe_unfilled(unfilled, label(specs[run.task].name, run.own))))
        return errors

    def _static_errors(self, run_ids: Sequence[RunId], runs: list[RunPaths]) -> list[CheckError]:
        """Find the errors for static sources that cover a path some run writes.

        Also finds the errors for writes of `runs` that a static source covers.

        A static source lists files by name, so a path a task creates is in it from the first invocation, whether
        or not the file exists yet. Records the writes it saw, for static sources that are added later.

        Args:
            run_ids: The runs to look for static sources in.
            runs: The writes and reads of the runs `run_ids` give, as `run_paths` returns them.

        Returns:
            One error for each conflict.
        """
        specs = self.zestfiles.specs
        callbacks = self.zestfiles.callbacks
        added = []
        for run_id in run_ids:
            run = self.graph.runs[run_id]
            decl = callbacks.tasks[run.task][1]
            if decl.static is None or specs[run.task].kind != ir.Kind.SOURCE:
                continue
            spec = specs[run.task]
            base = spec.locator.directory or os.path.dirname(spec.locator.zestfile)
            source_label = RunPaths(run_id, spec.name, spec.name, run.task, (), (), Reader.STATIC)
            skip = loader.owner_locations(decl.owner, self.zestfiles.settings.output_dir())
            covering = globbing.coverage(decl.static[0], base, decl.static[2], skip)
            added.append((run_id, source_label, _StaticSource(covering, base)))
        new = [(r, w) for r in runs for w in r.writes]
        errors = []

        def conflicts(
            source_label: RunPaths, source: _StaticSource, writes: Sequence[tuple[RunPaths, Write]]
        ) -> list[CheckError]:
            """Find the writes that a static source covers.

            Args:
                source_label: The source's paths for messages.
                source: What the source's patterns cover.
                writes: The writes to check, each with its run.

            Returns:
                One error for each write the source covers.
            """
            found = []
            for r, w in writes:
                pattern = source.covering(w.path, w.kind == ir.WriteKind.OUT)
                if pattern is not None:
                    found.append(static_source_conflict(source_label, w.path, r, w, pattern, source.base))
            return found

        for _, source_label, source in added:
            errors += conflicts(source_label, source, self._written)
        for source_label, source in (*self._static.values(), *((a, b) for _, a, b in added)):
            errors += conflicts(source_label, source, new)
        if not errors:
            self._static.update({run_id: (source_label, source) for run_id, source_label, source in added})
            self._written.extend(new)
        return errors

    def _source_errors(self, run_id: RunId, envelope: ResultEnvelope) -> list[CheckError]:
        """Find the errors for a source function that finished and returns a path another run writes.

        The error arises when nothing orders the source against that run.

        The returned paths are recorded as reads of the source. A static source isn't recorded: the check against
        what it could list covers the paths it lists (`_static_errors`).

        Args:
            run_id: The source run.
            envelope: Its result, whose `paths` are the paths it returned.

        Returns:
            One error for each conflict.
        """
        if not envelope.paths:
            return []
        found = self.graph.runs[run_id]
        spec = self.zestfiles.specs[found.task]
        decl = self.zestfiles.callbacks.tasks[found.task][1]
        if decl.static is not None:
            return []
        paths = tuple(envelope.paths)
        return self.access.add_reads(RunPaths(run_id, spec.name, spec.name, found.task, (), paths, Reader.SOURCE))
