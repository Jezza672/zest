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
from zest.core.ir import EachKind, Role, RunId, TaskId
from zest.core.locations import location_hash

DeferredId = str

_VALUES = (Role.VALUE, Role.INTERACTIVE)  # the roles whose value comes from the command line, a default or a link


class Run(NamedTuple):
    """A task with one parameter assignment."""

    id: RunId
    task: TaskId
    """The key of the task's spec."""
    assignment: tuple[tuple[str, Encoded], ...]
    """`own` plus the values of the dependencies' parameters that code in the dependencies doesn't fix."""
    own: tuple[tuple[str, Encoded], ...]
    """The values the task receives, `Unkeyed` ones included, in the order of its parameters."""
    location_hash: str
    """Covers the keyed part of `assignment`."""
    keyed: tuple[str, ...] = ()
    """Names the parameters that count towards `location_hash`."""


class Edge(NamedTuple):
    """The result of `producers` goes to a parameter of the consumer."""

    consumer: RunId
    param: str | None
    """The consumer's parameter; None for the decorator form."""
    producers: tuple[RunId, ...]
    swept: tuple[str, ...]
    """The parameters the producers differ in: empty for a single result, the fields of the keys of a mapping otherwise."""
    points: tuple[tuple[Encoded, ...], ...]
    """`points[i]` holds the values of `swept` for `producers[i]`."""
    node: DeferredId | None
    """The deferred node that will fill in the producers."""


class Deferred(NamedTuple):
    """A fan-out that waits for results."""

    id: DeferredId
    consumer: RunId
    param: str | None
    task: TaskId
    """The task that fans out."""
    awaiting: tuple[tuple[str, RunId], ...]
    """(swept parameter, producer run): the values of that parameter are the producer's result."""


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
    """Expansion needs the result of a run before it can go on: a task sweeps one of its own parameters over
    the result of a source. `producer` is that run, which is in `Expander.graph` with what it waits for. Once
    its values are given to `Expander.supply`, the same expansion can be asked for again."""

    def __init__(self, producer: RunId, task: str, param: str) -> None:
        super().__init__(f"{task} sweeps {param} over the result of run {producer}")
        self.producer = producer
        self.task = task
        self.param = param
        self.requested: TaskId | None = None  # the requested task whose expansion was waiting


class Callbacks(Protocol):
    """The way out of `expand`. Arguments are ids and encodings, so a compiled core could call it."""

    def convert(self, task: TaskId, name: str, raw: str) -> Encoded | CallbackError:
        """The value of the parameter `name` of `task` from its command-line text."""
        ...

    def each(self, callback: str, assignment: tuple[tuple[str, Encoded], ...]) -> list[Encoded] | CallbackError:
        """The values of an `each` function given the parameters it asks for."""
        ...


class Graph:
    """Runs and the edges between them. `order` lists dependencies before the runs that need them. `given` holds
    the command-line text that gave a task a value for a parameter, by task key and name; `raw` holds the
    command-line values the graph was expanded with."""

    __slots__ = ("deferred", "edges", "given", "order", "raw", "requested", "runs")

    def __init__(self) -> None:
        self.runs: dict[RunId, Run] = {}
        self.order: list[RunId] = []
        self.requested: list[RunId] = []
        self.edges: dict[RunId, list[Edge]] = {}
        self.deferred: dict[DeferredId, Deferred] = {}
        self.given: dict[tuple[TaskId, str], str] = {}
        self.raw: dict[str, str] = {}


class _Pending(NamedTuple):
    """A link that waits for the result of a source before it can be expanded."""

    target: TaskId
    flow: dict[str, Encoded]
    fixed: dict[str, Encoded]
    each_args: tuple[ir.Each, ...]
    known: dict[str, list[Encoded]]
    awaiting: tuple[tuple[str, RunId], ...]


class _Resolved(NamedTuple):
    """An expanded link."""

    param: str | None
    producers: tuple[RunId, ...]
    swept: tuple[str, ...]
    points: tuple[tuple[Encoded, ...], ...]
    fixed: dict[str, Encoded]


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
        """Give the values of the result of a run that expansion waited for (see `Awaiting`)."""
        self._supplied[producer] = list(values)

    def __call__(self, requested: Sequence[TaskId]) -> Graph:
        """The graph of runs for the requested tasks.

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

    # names -----------------------------------------------------------------------------------------------

    def _reachable(self, requested: Sequence[TaskId]) -> dict[TaskId, ir.TaskSpec]:
        seen: dict[TaskId, ir.TaskSpec] = {}
        todo = list(requested)
        while todo:
            tid = todo.pop()
            if tid in seen:
                continue
            spec = self.specs[tid]
            seen[tid] = spec
            for link in spec.links:
                if link.choose is not None:
                    todo.extend(t for _, t in link.choose.branches)
                else:
                    assert link.target is not None, "a link has a target or a choice"
                    todo.append(link.target)
                for each in link.each:
                    if each.kind == EachKind.TASK:
                        assert each.target is not None, "an `each` over a task has a target"
                        todo.append(each.target)
        return seen

    def _linked(self, reachable: Mapping[TaskId, ir.TaskSpec], requested: Sequence[TaskId]) -> dict[TaskId, set[str]]:
        """For each task, the names that every link reaching it fixes. A requested task has none: the command
        line reaches it directly."""
        fixed: dict[TaskId, set[str]] = {}
        for spec in reachable.values():
            for link in spec.links:
                targets = [t for _, t in link.choose.branches] if link.choose is not None else [link.target]
                names = {n for n, _ in link.fixed} | {e.param for e in link.each}
                for target in targets:
                    assert target is not None, "a link has a target or a choice"
                    fixed[target] = fixed[target] & names if target in fixed else set(names)
        for tid in requested:
            fixed[tid] = set()
        return fixed

    def _check_names(self, requested: Sequence[TaskId]) -> None:
        reachable = self._reachable(requested)
        linked = self._linked(reachable, requested)
        for given in self.raw:
            prefix, dot, name = given.rpartition(".")
            if not dot:
                prefix, name = None, given
            chosen = {tid: spec for tid, spec in reachable.items() if prefix is None or spec.name == prefix}
            if not chosen:
                names = sorted({spec.name for spec in reachable.values()})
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
        """The command-line text for a parameter: the one prefixed with the task's name, or the unprefixed one."""
        return self.raw.get(f"{spec.name}.{name}") if prefixed else self.raw.get(name)

    def _convert(self, tid: TaskId, spec: ir.TaskSpec, name: str, text: str) -> Encoded:
        key = (tid, name, text)
        if key not in self._converted:
            got = self.ask.convert(tid, name, text)
            if isinstance(got, CallbackError):
                raise UsageError(got.message)
            self._converted[key] = got
        return self._converted[key]

    def _each_values(self, each: ir.Each, vals: Mapping[str, Encoded]) -> list[Encoded]:
        if each.kind == EachKind.LIST:
            return list(each.values)
        assignment = tuple((a, vals[a]) for a in each.args if a in vals)
        assert each.callback is not None, "an `each` over a function names it"
        got = self.ask.each(each.callback, assignment)
        if isinstance(got, CallbackError):
            raise UsageError(got.message)
        return list(got)

    def _instantiate(self, tid: TaskId, flow: Mapping[str, Encoded], fixed: Mapping[str, Encoded]) -> Instance:
        spec = self.specs[tid]
        if tid in self._stack:
            names = [self.specs[t].name for t in [*self._stack[self._stack.index(tid) :], tid]]
            raise UsageError(f"tasks depend on each other: {' -> '.join(names)}")
        self._stack.append(tid)
        try:
            vals: dict[str, Encoded] = {}
            sweeps: list[tuple[ir.ParamSlot, list[Encoded] | None]] = []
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
                elif name in flow:
                    vals[name] = flow[name]
                elif plain is not None:
                    vals[name] = self._convert(tid, spec, name, plain)
                    if slot.sweep is not None:
                        sweeps.append((slot, [vals[name]]))
                elif slot.sweep is not None:
                    sweeps.append((slot, None))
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
                if given is None:
                    assert slot.sweep is not None, "only a parameter with a sweep waits for its values"
                    if slot.sweep.kind == EachKind.TASK:
                        producer = self._producer(slot.sweep, vals)
                        if producer not in self._supplied:
                            raise Awaiting(producer, spec.name, slot.name)
                        given = self._supplied[producer]
                    else:
                        given = self._each_values(slot.sweep, vals)
                lists.append(given)
            swept = tuple(slot.name for slot, _ in sweeps)
            points = []
            for combo in itertools.product(*lists):
                v2 = {**vals, **{n: e for n, e in zip(swept, combo, strict=True)}}
                points.append((tuple(combo), self._run(tid, spec, v2)))
            return Instance(swept, points)
        finally:
            self._stack.pop()

    def _run(self, tid: TaskId, spec: ir.TaskSpec, vals: dict[str, Encoded]) -> RunId:
        own = tuple((s.name, vals[s.name], s.keyed) for s in spec.params if s.role in _VALUES)
        memo_key = (spec.id, tuple((n, e.tag, e.data) for n, e, _ in own))
        if memo_key in self._memo:
            return self._memo[memo_key]
        graph = self._graph
        entries = list(own)
        seen = {(n, e.tag, e.data) for n, e, _ in own}
        links: list[tuple[ir.Link, _Resolved | _Pending]] = []
        for link in spec.links:
            target, each_args, fixed, known, waiting = self._plan_link(spec, link, vals)
            if waiting:
                awaiting = tuple((e.param, self._producer(e, vals)) for e in each_args if e.kind == EachKind.TASK)
                pending = _Pending(target, dict(vals), fixed, each_args, known, awaiting)
                links.append((link, pending))
                continue
            lists = [known[e.param] for e in each_args]
            res = self._expand_link(link.param, target, vals, fixed, each_args, lists)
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

    def _producer(self, each: ir.Each, flow: Mapping[str, Encoded]) -> RunId:
        assert each.target is not None, "an `each` over a task names it"
        inst = self._instantiate(each.target, flow, {})
        if len(inst.points) != 1 or inst.swept:
            name = self.specs[each.target].name
            raise UsageError(f"`each` can't take its values from `{name}`, because it runs more than once")
        return inst.points[0][1]

    def _plan_link(
        self, spec: ir.TaskSpec, link: ir.Link, vals: Mapping[str, Encoded]
    ) -> tuple[TaskId, tuple[ir.Each, ...], dict[str, Encoded], dict[str, list[Encoded]], bool]:
        target = link.target
        if link.choose is not None:
            label = vals[link.choose.param].text
            branches = dict(link.choose.branches)
            if label not in branches:
                raise UsageError(f"`{link.choose.param}` is `{label}`, but `{spec.name}` offers {', '.join(branches)}")
            target = branches[label]
        assert target is not None, "a link has a target or a choice"
        fixed = dict(link.fixed)
        known = {e.param: self._each_values(e, vals) for e in link.each if e.kind != EachKind.TASK}
        waiting = any(e.kind == EachKind.TASK for e in link.each)
        return target, link.each, fixed, known, waiting

    def _expand_link(
        self,
        param: str | None,
        target: TaskId,
        flow: Mapping[str, Encoded],
        fixed: dict[str, Encoded],
        each_args: tuple[ir.Each, ...],
        lists: list[list[Encoded]],
    ) -> _Resolved:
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


def _why_not(slot: ir.ParamSlot, task: str, linked: bool) -> str:
    """Why a command-line value can't reach a parameter."""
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
