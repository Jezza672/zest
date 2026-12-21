"""The graph of runs: the runs, the edges between them, and the walks over them (wiki Architecture §4).

A walk answers a question about the graph: what a run waits for, which runs consume a result, the chain from a
failed run to the requested runs, and which sources a run needs. Walks take task specs by key where they need
to know a task's links or kind, and see no Zestfile objects.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import NamedTuple

from zest.core.encoding import Encoded
from zest.core.ir import Kind, RunId, TaskId, TaskSpec

DeferredId = str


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
    """The parameters the producers differ in.

    Empty for a single result; otherwise the fields of the keys of a mapping.
    """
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


class Graph:
    """Runs and the edges between them, with the walks over them.

    `order` lists dependencies before the runs that need them. `given` holds the command-line text that gave a
    task a value for a parameter, by task key and name; `raw` holds the command-line values the graph was
    expanded with.
    """

    __slots__ = ("_consumers", "_indexed", "deferred", "edges", "given", "order", "raw", "requested", "runs")

    def __init__(self) -> None:
        """Start with no runs."""
        self.runs: dict[RunId, Run] = {}
        self.order: list[RunId] = []
        self.requested: list[RunId] = []
        self.edges: dict[RunId, list[Edge]] = {}
        self.deferred: dict[DeferredId, Deferred] = {}
        self.given: dict[tuple[TaskId, str], str] = {}
        self.raw: dict[str, str] = {}
        self._consumers: dict[RunId, list[RunId]] = {}
        self._indexed = -1

    def consumers(self) -> dict[RunId, list[RunId]]:
        """Find the runs that consume each run's result, from the edges as they are now.

        Returns:
            For each run that has a consumer, the consumers in edge order. The index is rebuilt after the
            graph has grown.
        """
        if self._indexed != len(self.runs):
            self._consumers = {}
            for consumer, edges in self.edges.items():
                for edge in edges:
                    for producer in edge.producers:
                        self._consumers.setdefault(producer, []).append(consumer)
            self._indexed = len(self.runs)
        return self._consumers

    def dependants(self, run_ids: Collection[RunId]) -> set[RunId]:
        """Find the runs that wait, directly or through other runs, for any of `run_ids`.

        Args:
            run_ids: The runs to start from.

        Returns:
            Every run that consumes the result of one of them or of a run found this way. The starting runs
            are included only when one of them waits for another.
        """
        consumers = self.consumers()
        found: set[RunId] = set()
        todo = list(run_ids)
        while todo:
            for consumer in consumers.get(todo.pop(), ()):
                if consumer not in found:
                    found.add(consumer)
                    todo.append(consumer)
        return found

    def chains(self, run_id: RunId) -> list[list[RunId]]:
        """Find the shortest chain of runs from each requested run that needs `run_id` (or is it) down to `run_id`.

        Args:
            run_id: The run to reach.

        Returns:
            One chain per requested run, nearest the request first, ending in `run_id`. When no requested run
            needs it, the one chain `[run_id]`.
        """
        consumers = self.consumers()
        toward: dict[RunId, RunId | None] = {run_id: None}
        todo = [run_id]
        while todo:
            current = todo.pop(0)
            for consumer in consumers.get(current, ()):
                if consumer not in toward:
                    toward[consumer] = current
                    todo.append(consumer)
        chains = []
        for requested in self.requested:
            if requested in toward:
                chain = [requested]
                step = toward[requested]
                while step is not None:
                    chain.append(step)
                    step = toward[step]
                chains.append(chain)
        return chains or [[run_id]]

    def closure(self, run_id: RunId) -> list[RunId]:
        """Find the run and everything it waits for, nearest first, each once.

        Args:
            run_id: The run to start from.

        Returns:
            The run, then the producers of its edges, then theirs, each run once.
        """
        found = [run_id]
        for known in found:
            for edge in self.edges.get(known, ()):
                found.extend(p for p in edge.producers if p not in found)
        return found

    def linked(self, run_id: RunId, specs: Mapping[TaskId, TaskSpec]) -> set[str]:
        """Find the names of the parameters of a run that a link fixes or sweeps.

        Args:
            run_id: The run whose parameters to name.
            specs: The task specs, by key.

        Returns:
            The parameters that the links of the run's consumers give a value to.
        """
        names: set[str] = set()
        for consumer in self.consumers().get(run_id, ()):
            links = specs[self.runs[consumer].task].links
            for link, edge in zip(links, self.edges[consumer], strict=True):
                if run_id in edge.producers:
                    names |= {n for n, _ in link.fixed} | {e.param for e in link.each}
        return names

    def sources_of(self, run_id: RunId, specs: Mapping[TaskId, TaskSpec]) -> set[RunId] | None:
        """Find the run and the sources it needs.

        Args:
            run_id: The run to start from.
            specs: The task specs, by key.

        Returns:
            The run and every run it waits for, when all of them are sources whose edges are expanded. None
            when the run, or something it waits for, is a task or waits for a fan-out that isn't expanded.
        """
        found = [run_id]
        for known in found:
            if specs[self.runs[known].task].kind != Kind.SOURCE:
                return None
            for edge in self.edges.get(known, ()):
                if edge.node is not None:
                    return None
                found.extend(p for p in edge.producers if p not in found)
        return set(found)

    def pending_run(self, run_ids: Sequence[RunId]) -> RunId | None:
        """Find a run that has to finish before the runs `run_ids` have known inputs.

        Args:
            run_ids: The runs of one task.

        Returns:
            A producer, or the first producer a fan-out waits for; None when every input is known.
        """
        for run_id in run_ids:
            for edge in self.edges.get(run_id, ()):
                if edge.node is not None:
                    return self.deferred[edge.node].awaiting[0][1]
                if edge.producers:
                    return edge.producers[0]
        return None
