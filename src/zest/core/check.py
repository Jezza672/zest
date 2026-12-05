"""Checks before anything runs (architecture.md §4). Only the structural checks of the graph live here."""

from collections.abc import Mapping

from zest.core.errors import CheckError
from zest.core.expand import Graph
from zest.core.ir import VALUE, TaskId, TaskSpec


def check(graph: Graph, specs: Mapping[TaskId, TaskSpec]) -> list[CheckError]:
    """The structural errors of the tasks in `graph`.

    A link may only fix or sweep a parameter that its target takes as a value. The error names the task that
    declares the link, the parameter and the target. Returns an empty list when the graph is sound.
    """
    errors: list[CheckError] = []
    for tid in dict.fromkeys(run.task for run in graph.runs.values()):
        spec = specs[tid]
        for link in spec.links:
            targets = (
                [t for _, t in link.choose.branches] if link.choose else [link.target]
            )
            names = [name for name, _ in link.fixed] + [e.param for e in link.each]
            for target in targets:
                taken = {s.name for s in specs[target].params if s.role == VALUE}
                for name in names:
                    if name not in taken:
                        errors.append(
                            CheckError(
                                f"`{spec.name}` fixes `{name}`, which `{specs[target].name}` doesn't take"
                            )
                        )
    return errors
