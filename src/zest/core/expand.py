"""Expansion: from requested tasks to a graph of runs (wiki Architecture §4).

Starting from the requested tasks, expansion follows links and creates runs. The core sees only task
specs, encoded values and ids; the one way out is `Callbacks`, which converts a raw command-line value and
calls an `each(lambda ...)` in the frontend.

A fan-out whose values come from a task's result is a deferred node. It expands when the producing runs
have finished, through `Expander.deferred`.
"""

import difflib
import hashlib
import itertools
from collections.abc import Mapping, Sequence
from typing import NamedTuple, Protocol

from zest.core import ir
from zest.core.encoding import Encoded
from zest.core.errors import CallbackError, UsageError
from zest.core.graph import Deferred, DeferredId, Edge, Graph, Run
from zest.core.ir import EachKind, Role, RunId, TaskId
from zest.core.locations import location_hash

_VALUES = (Role.VALUE, Role.INTERACTIVE)  # the roles whose value comes from the command line, a default or a link


class GraphDelta(NamedTuple):
    """What a deferred node added."""

    runs: tuple[Run, ...]
    """The new runs."""
    edge: Edge
    """The edge that replaces the node's placeholder."""


class Instance(NamedTuple):
    """The runs one request of a task makes."""

    swept: tuple[str, ...]
    """The swept parameter names."""
    points: list[tuple[tuple[Encoded, ...], RunId]]
    """(values, run id) pairs."""


class Awaiting(Exception):
    """Raised when expansion needs the result of a run before it can go on.

    That happens when a task sweeps one of its own parameters over the result of a source. The producer is in
    `Expander.graph` with what it waits for. Once its values are given to `Expander.supply`, the same expansion
    can be asked for again.

    Attributes:
        producer: The run whose result is needed.
        task: The name of the task that sweeps.
        param: The swept parameter.
        requested: The requested task whose expansion was waiting; set by `Expander.__call__`.
    """

    def __init__(self, producer: RunId, task: str, param: str) -> None:
        """Record what expansion is waiting for.

        Args:
            producer: The run whose result is needed.
            task: The name of the task that sweeps.
            param: The swept parameter.
        """
        super().__init__(f"{task} sweeps {param} over the result of run {producer}")
        self.producer = producer
        self.task = task
        self.param = param
        self.requested: TaskId | None = None  # the requested task whose expansion was waiting


class Callbacks(Protocol):
    """The way out of `expand`. Arguments are ids and encodings, so a compiled core could call it."""

    def convert(self, task: TaskId, name: str, raw: str) -> Encoded | CallbackError:
        """Convert a command-line value to the value of a parameter.

        Args:
            task: The task the parameter belongs to.
            name: The parameter's name.
            raw: The text from the command line.

        Returns:
            The encoded value, or the error to show the user.
        """
        ...

    def each(self, callback: str, assignment: tuple[tuple[str, Encoded], ...]) -> list[Encoded] | CallbackError:
        """Call an `each` function.

        Args:
            callback: The name that identifies the function.
            assignment: The values of the parameters the function asks for.

        Returns:
            The encoded values, or the error to show the user.
        """
        ...


class _Flowing(NamedTuple):
    """A value a task passes down to its dependencies, with the parameter it is the value of."""

    value: Encoded
    """The value the task resolved."""
    slot: ir.ParamSlot
    """The task's parameter."""
    definition_default: bool
    """Whether the value is the default of a `@parameter` of the task's Zestfile."""


def _same_parameter(consumer: ir.ParamSlot, dependency: ir.ParamSlot) -> bool:
    """Say whether a value of one task's parameter is the value of a dependency's parameter of the same name.

    Parameters of one type are the same parameter, and so are parameters that no `@parameter` defines. A
    `@parameter` and a parameter of another type aren't the same, because the `@parameter` gives its value another
    meaning.

    Args:
        consumer: The parameter of the task that passes its value down.
        dependency: The parameter of the dependency.

    Returns:
        True when they have the same type, or neither is a `@parameter`.
    """
    return consumer.type_ref == dependency.type_ref or not (consumer.shared or dependency.shared)


def _passed_down(flowing: _Flowing, dependency: ir.ParamSlot) -> str | Encoded | None:
    """Decide what a dependency's parameter receives from the value of the same name that its dependant passes down.

    The default of a `@parameter` belongs to the Zestfile that defines it, so it doesn't reach a dependency that
    another definition or type gives meaning to. Every other value, such as one from `bind`, a sweep or a link, is
    the user's, and the dependency's own definition reads it.

    Args:
        flowing: The dependant's value and its parameter.
        dependency: The parameter of the dependency.

    Returns:
        The value itself when both are the same parameter; its text, for the dependency to convert, when they are
        different parameters; None when the value is a definition's default that doesn't pass.
    """
    if _same_parameter(flowing.slot, dependency):
        return flowing.value
    return None if flowing.definition_default else flowing.value.text


class _Pending(NamedTuple):
    """A link that waits for the result of a source before it can be expanded."""

    target: TaskId
    """The task the link depends on."""
    flow: dict[str, _Flowing]
    """The values passed through from the consumer."""
    fixed: dict[str, Encoded]
    """The values the link fixes."""
    each_args: tuple[ir.Each, ...]
    """The link's sweeps."""
    known: dict[str, list[Encoded]]
    """The values of the sweeps that don't wait, by parameter."""
    awaiting: tuple[tuple[str, RunId], ...]
    """(parameter, producer run) pairs for the sweeps that wait."""


class _Resolved(NamedTuple):
    """An expanded link."""

    param: str | None
    """The parameter that receives the result; None for the decorator form."""
    producers: tuple[RunId, ...]
    """The runs the link depends on."""
    swept: tuple[str, ...]
    """The swept parameter names."""
    points: tuple[tuple[Encoded, ...], ...]
    """The swept values of each producer, in the order of `producers`."""
    fixed: dict[str, Encoded]
    """The values the link fixes."""


class Expander:
    """Expands requests against a set of task specs and the raw command-line values.

    One expander serves one invocation: it remembers the runs it made, so a run requested twice is one run.
    """

    def __init__(
        self,
        specs: Mapping[TaskId, ir.TaskSpec],
        raw: Mapping[str, str],
        ask: Callbacks,
    ) -> None:
        """Make an expander for one invocation.

        Args:
            specs: The spec of every task that can be reached, by id.
            raw: The command-line values, by name, with a `task.` prefix where one was given.
            ask: How to convert values and call `each` functions.
        """
        self.specs = specs
        self.raw = raw
        self.ask = ask
        self._converted: dict[tuple[TaskId, str, str], Encoded] = {}
        self._memo: dict[tuple, RunId] = {}
        self._entries: dict[RunId, tuple] = {}
        self._pending: dict[DeferredId, _Pending] = {}
        self._stack: list[TaskId] = []
        self._graph = Graph()
        self._supplied: dict[RunId, list[Encoded]] = {}

    @property
    def graph(self) -> Graph:
        """The graph being built; after `Awaiting`, the runs made so far."""
        return self._graph

    def supply(self, producer: RunId, values: Sequence[Encoded]) -> None:
        """Give the result of a run that expansion waited for (see `Awaiting`).

        Args:
            producer: The run `Awaiting` named.
            values: The values of its result.
        """
        self._supplied[producer] = list(values)

    def __call__(self, requested: Sequence[TaskId]) -> Graph:
        """Expand the requested tasks into a graph of runs.

        Args:
            requested: The tasks named on the command line.

        Returns:
            The graph, with the requested runs in `graph.requested`.

        Raises:
            UsageError: a command-line name no task takes, a value that can't be converted, a required
                parameter without a value, a dependency cycle or a link that names a parameter the target lacks.
            Awaiting: a task sweeps one of its own parameters over the result of a source that hasn't been
                evaluated. Expansion starts again, with the supplied values, on the next call.
        """
        self._check_names(requested)
        graph = self._graph = Graph()
        self._memo.clear()
        self._entries.clear()
        self._pending.clear()
        self._stack.clear()
        graph.raw = dict(self.raw)
        for tid in requested:
            try:
                instance = self._instantiate(tid, {}, {})
            except Awaiting as waiting:
                waiting.requested = tid
                raise
            for _, run_id in instance.points:
                if run_id not in graph.requested:
                    graph.requested.append(run_id)
        return graph

    def deferred(self, graph: Graph, node: DeferredId, values: Mapping[str, Sequence[Encoded]]) -> GraphDelta:
        """Expand a deferred node once its producers have finished.

        `values` maps each awaited parameter to the values of its producer's result. The graph gains the
        new runs and the node's edge gets its producers; the node leaves `graph.deferred`.

        Args:
            graph: The graph the node is in.
            node: The deferred node.
            values: The values of each awaited parameter.

        Returns:
            The new runs and the edge that replaces the node's placeholder.

        Raises:
            UsageError: The sweep is over a source that is only reached after another task has run.
        """
        pending = self._pending.pop(node)
        d = graph.deferred.pop(node)
        self._graph = graph
        first = len(graph.order)
        lists = [
            list(values[e.param]) if e.kind == EachKind.TASK else pending.known[e.param] for e in pending.each_args
        ]
        try:
            res = self._expand_link(
                d.param,
                pending.target,
                pending.flow,
                pending.fixed,
                pending.each_args,
                lists,
            )
        except Awaiting as waiting:
            raise UsageError(
                f"`{waiting.task}` sweeps `{waiting.param}` over a source, but it is reached only after another "
                "task has run, so the source can't be evaluated first. Give the values with `each(...)` on the link"
            ) from None
        edge = Edge(d.consumer, d.param, res.producers, res.swept, res.points, None)
        edges = graph.edges[d.consumer]
        edges[next(i for i, e in enumerate(edges) if e.node == node)] = edge
        return GraphDelta(tuple(graph.runs[r] for r in graph.order[first:]), edge)

    def restrict(self, graph: Graph, keep: Sequence[RunId]) -> None:
        """Drop the runs that none of `keep` needs, and make `keep` the requested runs.

        A run is needed when a kept run consumes its result, directly or through other runs, or waits for it in a
        deferred fan-out. The expander forgets the dropped runs too, so a later expansion that reaches the same
        values makes them again.

        Args:
            graph: The graph this expander built.
            keep: The runs to keep as the requested runs, in the order `graph.requested` is to have.
        """
        needed: set[RunId] = set()
        todo = list(keep)
        while todo:
            run_id = todo.pop()
            if run_id in needed:
                continue
            needed.add(run_id)
            for edge in graph.edges[run_id]:
                todo.extend(edge.producers)
                if edge.node is not None:
                    todo.extend(producer for _, producer in graph.deferred[edge.node].awaiting)
        for run_id in [r for r in graph.runs if r not in needed]:
            del graph.runs[run_id]
            del graph.edges[run_id]
            del self._entries[run_id]
        graph.order = [r for r in graph.order if r in needed]
        graph.requested = list(keep)
        for node_id in [n for n, node in graph.deferred.items() if node.consumer not in needed]:
            del graph.deferred[node_id]
            del self._pending[node_id]
        for memo_key in [k for k, r in self._memo.items() if r not in needed]:
            del self._memo[memo_key]

    # names -----------------------------------------------------------------------------------------------

    def _reachable(self, requested: Sequence[TaskId]) -> dict[TaskId, ir.TaskSpec]:
        """Find every task the requested tasks depend on, directly or not, including themselves.

        Args:
            requested: The tasks named on the command line.

        Returns:
            The spec of each task, by task id.
        """
        return reachable(self.specs, requested)

    def _linked(self, reachable: Mapping[TaskId, ir.TaskSpec], requested: Sequence[TaskId]) -> dict[TaskId, set[str]]:
        """Find the names that every link reaching a task fixes, for each task.

        A requested task has none: the command line reaches it directly.

        Args:
            reachable: The tasks the requested tasks depend on.
            requested: The tasks named on the command line.

        Returns:
            For each reachable task, the parameter names that every link reaching it fixes, or an empty set when the
            task is requested.
        """
        fixed: dict[TaskId, set[str]] = {}
        for spec in reachable.values():
            for link in spec.links:
                names = {n for n, _ in link.fixed} | {e.param for e in link.each}
                for target in link.targets():
                    fixed[target] = fixed[target] & names if target in fixed else set(names)
        for tid in requested:
            fixed[tid] = set()
        return fixed

    def _check_names(self, requested: Sequence[TaskId]) -> None:
        """Check that every command-line name reaches a parameter the command line can set.

        Args:
            requested: The tasks named on the command line.

        Raises:
            UsageError: A name matches no task, no parameter, or only parameters that can't be set.
        """
        reachable = self._reachable(requested)
        linked = self._linked(reachable, requested)
        for given in self.raw:
            prefix, dot, name = given.rpartition(".")
            if not dot:
                prefix, name = None, given
            chosen = {tid: spec for tid, spec in reachable.items() if prefix is None or prefix in spec.prefixes}
            if not chosen:
                names = sorted({p for spec in reachable.values() for p in spec.prefixes})
                close = difflib.get_close_matches(prefix or "", names, n=3)
                hint = f" Did you mean `{close[0]}`?" if close else ""
                raise UsageError(
                    f"nothing in this invocation is called `{prefix}`, so `{given}` has no task to go to.{hint}"
                )
            found = [(tid, slot) for tid, spec in chosen.items() for slot in spec.params if slot.name == name]
            if any(slot.settable and slot.name not in linked.get(tid, ()) for tid, slot in found):
                continue
            if found:
                tid, slot = found[0]
                raise UsageError(_why_not(slot, chosen[tid].name, slot.name in linked.get(tid, ())))
            settable = sorted({slot.name for spec in chosen.values() for slot in spec.params if slot.settable})
            close = difflib.get_close_matches(name, settable, n=3)
            if close:
                raise UsageError(f"nothing in this invocation takes `{given}`. Did you mean `{close[0]}`?")
            known = ", ".join(f"`{n}`" for n in settable) or "none"
            raise UsageError(f"nothing in this invocation takes `{given}`\nthe parameters you can set are: {known}")

    # runs ------------------------------------------------------------------------------------------------

    def _text(self, spec: ir.TaskSpec, name: str, prefixed: bool) -> str | None:
        """Find the command-line text for a parameter.

        Args:
            spec: The task the parameter belongs to.
            name: The parameter's name.
            prefixed: Look for the value with a prefix that names the task or its Zestfile, the task's own first;
                otherwise for the unprefixed one.

        Returns:
            The text, or None when the command line has none.
        """
        if not prefixed:
            return self.raw.get(name)
        return next((self.raw[k] for p in spec.prefixes if (k := f"{p}.{name}") in self.raw), None)

    def _convert(self, tid: TaskId, spec: ir.TaskSpec, name: str, text: str) -> Encoded:
        """Convert command-line text to a parameter's value, once for each distinct text.

        Args:
            tid: The task.
            spec: The task's spec.
            name: The parameter's name.
            text: The text from the command line.

        Returns:
            The encoded value.

        Raises:
            UsageError: The text can't be converted.
        """
        key = (tid, name, text)
        if key not in self._converted:
            got = self.ask.convert(tid, name, text)
            if isinstance(got, CallbackError):
                raise UsageError(got.message)
            self._converted[key] = got
        return self._converted[key]

    def _each_values(self, each: ir.Each, vals: Mapping[str, Encoded]) -> list[Encoded]:
        """Find the values an `each` that isn't over a task's result sweeps.

        Args:
            each: The sweep.
            vals: The values of the consumer's parameters, from which a function's arguments are taken.

        Returns:
            The values, in the order the `each` gives them.

        Raises:
            UsageError: The function fails.
        """
        if each.callback is None:  # a list of values; an `each` over a function names its callback
            return list(each.values)
        assignment = tuple((a, vals[a]) for a in each.args if a in vals)
        got = self.ask.each(each.callback, assignment)
        if isinstance(got, CallbackError):
            raise UsageError(got.message)
        return list(got)

    def _instantiate(self, tid: TaskId, flow: Mapping[str, _Flowing], fixed: Mapping[str, Encoded]) -> Instance:
        """Make the runs one request of a task needs, one for each point of its own sweeps.

        Args:
            tid: The task.
            flow: The values passed through from the consumer, used for a parameter the link doesn't fix.
            fixed: The values the link fixes.

        Returns:
            The swept parameter names and, for each point of the sweeps, its values and its run.

        Raises:
            UsageError: A parameter has no value, a value is bad, or the tasks depend on each other in a cycle.
            Awaiting: A sweep needs the result of a source that hasn't been supplied.
        """
        spec = self.specs[tid]
        if tid in self._stack:
            names = [self.specs[t].name for t in [*self._stack[self._stack.index(tid) :], tid]]
            raise UsageError(f"tasks depend on each other: {' -> '.join(names)}")
        self._stack.append(tid)
        try:
            vals: dict[str, Encoded] = {}
            sweeps: list[tuple[ir.ParamSlot, list[Encoded] | ir.Each]] = []  # an `Each` waits for its values
            for slot in spec.params:
                if slot.role not in _VALUES:
                    continue
                name = slot.name
                prefixed = self._text(spec, name, True)
                plain = self._text(spec, name, False)
                if name in fixed:
                    vals[name] = fixed[name]
                elif slot.fixed and slot.default is not None:
                    vals[name] = slot.default
                elif prefixed is not None:
                    vals[name] = self._convert(tid, spec, name, prefixed)
                    if slot.sweep is not None:
                        sweeps.append((slot, [vals[name]]))
                elif name in flow and (passed := _passed_down(flow[name], slot)) is not None:
                    vals[name] = passed if isinstance(passed, Encoded) else self._convert(tid, spec, name, passed)
                elif plain is not None:
                    vals[name] = self._convert(tid, spec, name, plain)
                    if slot.sweep is not None:
                        sweeps.append((slot, [vals[name]]))
                elif slot.sweep is not None:
                    sweeps.append((slot, slot.sweep))
                elif slot.default is not None:
                    vals[name] = slot.default
                else:
                    raise UsageError(
                        f"`{spec.name}` needs a value for `{name}`. Give it on the command line as `{name}=...`"
                    )
                if name not in fixed and not slot.fixed:
                    text = prefixed if prefixed is not None else plain
                    if (
                        text is not None
                        and name in vals
                        and self._convert(tid, spec, name, text).data == vals[name].data
                    ):
                        self._graph.given[(tid, name)] = text
            lists = []
            for slot, given in sweeps:
                if isinstance(given, ir.Each):
                    if given.kind == EachKind.TASK:
                        producer = self._producer(given, _flowing(spec, vals))
                        if producer not in self._supplied:
                            raise Awaiting(producer, spec.name, slot.name)
                        values = self._supplied[producer]
                    else:
                        values = self._each_values(given, vals)
                else:
                    values = given
                lists.append(values)
            swept = tuple(slot.name for slot, _ in sweeps)
            points = []
            for combo in itertools.product(*lists):
                v2 = {**vals, **{n: e for n, e in zip(swept, combo, strict=True)}}
                points.append((tuple(combo), self._run(tid, spec, v2)))
            return Instance(swept, points)
        finally:
            self._stack.pop()

    def _run(self, tid: TaskId, spec: ir.TaskSpec, vals: dict[str, Encoded]) -> RunId:
        """Make the run of a task for one set of parameter values, with its dependencies, or find it again.

        Args:
            tid: The task.
            spec: The task's spec.
            vals: The value of each of the task's own parameters.

        Returns:
            The run's id, which depends on the task and every value it receives, including those it passes on.
        """
        own = tuple((s.name, vals[s.name], s.keyed) for s in spec.params if s.role in _VALUES)
        memo_key = (spec.id, tuple((n, e.tag, e.data) for n, e, _ in own))
        if memo_key in self._memo:
            return self._memo[memo_key]
        graph = self._graph
        flow = _flowing(spec, vals)
        entries = list(own)
        seen = {(n, e.tag, e.data) for n, e, _ in own}
        links: list[tuple[ir.Link, _Resolved | _Pending]] = []
        for link in spec.links:
            target, each_args, fixed, known, waiting = self._plan_link(spec, link, vals)
            if waiting:
                awaiting = tuple((e.param, self._producer(e, flow)) for e in each_args if e.kind == EachKind.TASK)
                pending = _Pending(target, flow, fixed, each_args, known, awaiting)
                links.append((link, pending))
                continue
            lists = [known[e.param] for e in each_args]
            res = self._expand_link(link.param, target, flow, fixed, each_args, lists)
            links.append((link, res))
            skip = set(res.swept) | set(fixed)
            for producer in res.producers:
                for n, e, k in self._entries[producer]:
                    if n not in skip and (n, e.tag, e.data) not in seen:
                        seen.add((n, e.tag, e.data))
                        entries.append((n, e, k))
        h = hashlib.sha256(spec.id.encode())
        for n, e, _ in sorted(entries, key=lambda x: (x[0], x[1].tag, x[1].data)):
            for part in (n.encode(), e.tag.encode(), e.data):
                h.update(b"%d:" % len(part) + part)
        run_id = h.hexdigest()[:16]
        run = Run(
            run_id,
            tid,
            tuple((n, e) for n, e, _ in entries),
            tuple((n, e) for n, e, _ in own),
            location_hash((n, e) for n, e, k in entries if k),
            tuple(dict.fromkeys(n for n, _, k in entries if k)),
        )
        self._memo[memo_key] = run_id
        self._entries[run_id] = tuple(entries)
        graph.runs[run_id] = run
        graph.order.append(run_id)
        placed = []
        for index, (link, res) in enumerate(links):
            if isinstance(res, _Pending):
                node_id = f"{run_id}/{index}"
                self._pending[node_id] = res
                graph.deferred[node_id] = Deferred(node_id, run_id, link.param, res.target, res.awaiting)
                placed.append(Edge(run_id, link.param, (), (), (), node_id))
            else:
                placed.append(Edge(run_id, link.param, res.producers, res.swept, res.points, None))
        graph.edges[run_id] = placed
        return run_id

    def _producer(self, each: ir.Each, flow: Mapping[str, _Flowing]) -> RunId:
        """Find the run whose result an `each` over a task sweeps.

        Args:
            each: The sweep.
            flow: The values passed through from the consumer.

        Returns:
            The run of the task the `each` names.

        Raises:
            UsageError: The task runs more than once.
        """
        (target,) = each.targets()
        inst = self._instantiate(target, flow, {})
        if len(inst.points) != 1 or inst.swept:
            name = self.specs[target].name
            raise UsageError(f"`each` can't take its values from `{name}`, because it runs more than once")
        return inst.points[0][1]

    def _plan_link(
        self, spec: ir.TaskSpec, link: ir.Link, vals: Mapping[str, Encoded]
    ) -> tuple[TaskId, tuple[ir.Each, ...], dict[str, Encoded], dict[str, list[Encoded]], bool]:
        """Work out what a link needs before it can be expanded.

        Args:
            spec: The task that declares the link.
            link: The link.
            vals: The values of the task's parameters.

        Returns:
            The target task, the link's sweeps, the values it fixes, the values of the sweeps that are known, and
            whether a sweep waits for the result of a task.

        Raises:
            UsageError: A `choose` has a value that none of its branches offers.
        """
        if link.choose is None:
            (target,) = link.targets()
        else:
            label = vals[link.choose.param].text
            branches = dict(link.choose.branches)
            if label not in branches:
                raise UsageError(f"`{link.choose.param}` is `{label}`, but `{spec.name}` offers {', '.join(branches)}")
            target = branches[label]
        fixed = dict(link.fixed)
        known = {e.param: self._each_values(e, vals) for e in link.each if e.kind != EachKind.TASK}
        waiting = any(e.kind == EachKind.TASK for e in link.each)
        return target, link.each, fixed, known, waiting

    def _expand_link(
        self,
        param: str | None,
        target: TaskId,
        flow: Mapping[str, _Flowing],
        fixed: dict[str, Encoded],
        each_args: tuple[ir.Each, ...],
        lists: list[list[Encoded]],
    ) -> _Resolved:
        """Make the runs a link depends on, one request for each combination of its sweeps.

        Args:
            param: The parameter that receives the result; None for the decorator form.
            target: The task the link depends on.
            flow: The values passed through from the consumer.
            fixed: The values the link fixes.
            each_args: The link's sweeps.
            lists: The values of each sweep, in the order of `each_args`.

        Returns:
            The runs the link depends on, with the sweeps and the points they were made for.
        """
        producers: list[RunId] = []
        points: list[tuple[Encoded, ...]] = []
        inner: tuple[str, ...] = ()
        for combo in itertools.product(*lists):
            f2 = {
                **fixed,
                **{e.param: v for e, v in zip(each_args, combo, strict=True)},
            }
            inst = self._instantiate(target, flow, f2)
            inner = inst.swept
            for sweep_values, run_id in inst.points:
                producers.append(run_id)
                points.append((*combo, *sweep_values))
        swept = (*(e.param for e in each_args), *inner)
        return _Resolved(param, tuple(producers), swept, tuple(points), fixed)


def reachable(specs: Mapping[TaskId, ir.TaskSpec], requested: Sequence[TaskId]) -> dict[TaskId, ir.TaskSpec]:
    """Find every task that some tasks depend on, directly or not, including themselves.

    Args:
        specs: Every loaded task spec, by key.
        requested: The tasks to start from.

    Returns:
        The spec of each task, by key.
    """
    seen: dict[TaskId, ir.TaskSpec] = {}
    todo = list(requested)
    while todo:
        tid = todo.pop()
        if tid in seen:
            continue
        spec = specs[tid]
        seen[tid] = spec
        for link in spec.links:
            todo.extend(link.targets())
            for each in link.each:
                todo.extend(each.targets())
    return seen


def _flowing(spec: ir.TaskSpec, vals: Mapping[str, Encoded]) -> dict[str, _Flowing]:
    """Collect the values a task passes down to its dependencies.

    Args:
        spec: The task.
        vals: The task's values, by parameter name.

    Returns:
        Each value with the parameter it belongs to.
    """
    return {
        s.name: _Flowing(vals[s.name], s, bool(s.shared) and not s.fixed and vals[s.name] == s.default)
        for s in spec.params
        if s.name in vals
    }


def _why_not(slot: ir.ParamSlot, task: str, linked: bool) -> str:
    """Explain why a command-line value can't reach a parameter.

    Args:
        slot: The parameter.
        task: The task's name.
        linked: Whether a `needs` link that reaches the task fixes the parameter.

    Returns:
        The message, naming the parameter and the reason.
    """
    name = f"`{slot.name}` of `{task}`"
    if linked and slot.role in _VALUES:
        return f"{name} is fixed by the `needs` link that reaches it, so it can't be set from the command line"
    if slot.fixed:
        return f"{name} is fixed by `bind`, so it can't be set from the command line"
    reason = {
        Role.NEEDS: "is a dependency",
        Role.OUT: "is an output directory",
        Role.SCRATCH: "is a scratch directory",
    }.get(slot.role)
    if reason is None:
        return f"{name} collects the arguments after `--`, so it can't be set with `key=value`"
    return f"{name} {reason}, so it can't be set from the command line"
