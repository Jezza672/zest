"""The text of the commands that stop after loading: the task list and `--help` (wiki Architecture §8).

This module and what it imports stay off the executor and the state layer, so these commands start fast (J45).
"""

from zest.core import ir
from zest.core.ir import TaskSpec
from zest.frontend import values
from zest.session.graphing import Plan
from zest.session.loading import Zestfiles


def task_list(specs: dict[str, TaskSpec], show_all: bool) -> list[tuple[str, str, bool]]:
    """List the tasks for the task list: name, one-line description and whether it is cached.

    The tasks come in the order the Zestfile defines them. A task is marked cached from its declarations: it
    produces files or is `@cached` or `@test`, and isn't `@always` or `@interactive`.

    Args:
        specs: The specs of the Zestfile's tasks.
        show_all: Include hidden tasks.

    Returns:
        One `(name, description, cached)` tuple for each task.
    """
    return [
        (
            name,
            spec.summary,
            bool(spec.flags & ir.Flag.CACHED)
            and not spec.flags & (ir.Flag.ALWAYS | ir.Flag.INTERACTIVE)
            and spec.kind == ir.Kind.TASK,
        )
        for name, spec in specs.items()
        if show_all or not spec.hidden
    ]


def shared_parameters(zestfiles: Zestfiles) -> list[tuple[str, str, str, str]]:
    """List the `@parameter`s of the nearest Zestfile.

    Args:
        zestfiles: The loaded Zestfiles.

    Returns:
        One `(name, type or choices, description, default)` tuple for each parameter; empty when there is no
        Zestfile.
    """
    loaded = zestfiles.nearest_loaded()
    return [tuple(row) for row in values.shared_rows(loaded)] if loaded is not None else []


class TaskHelp:
    """What `--help` shows about one requested task: its name, documentation, parameters, needs and outputs.

    Attributes:
        name: The task's name.
        doc: The task's docstring.
        rows: (name, type or choices, description, status and origin) for each parameter.
        outputs: The output directories.
        args: The names of the `*args` parameters.
        needs: (dependency, what it depends on in turn) for each dependency, nearest first.
    """

    __slots__ = ("args", "doc", "name", "needs", "outputs", "rows")

    def __init__(
        self,
        name: str,
        doc: str,
        rows: list[tuple[str, str, str, str]],
        outputs: list[str],
        args: list[str],
        needs: list[tuple[str, list[str]]],
    ) -> None:
        """Hold what `--help` shows.

        Args:
            name: The task's name.
            doc: The task's docstring.
            rows: (name, type or choices, description, status and origin) for each parameter.
            outputs: The output directories.
            args: The names of the `*args` parameters.
            needs: (dependency, what it depends on in turn) for each dependency, nearest first.
        """
        self.name = name
        self.doc = doc
        self.rows = rows  # (name, type or choices, description, status and origin) per parameter
        self.outputs = outputs
        self.args = args  # names of `*args` parameters
        self.needs = needs  # (dependency, what it depends on in turn), nearest first


def task_help(plan: Plan, resolved: list[values.Resolved], index: int, locations: list[str]) -> TaskHelp:
    """Collect what `--help` shows for a task.

    That is the parameters of the task and of everything it depends on, each with the task it comes from and
    where its value comes from, the pass-through arguments, the dependency chain and where outputs go.

    Args:
        plan: The declared shape of the requested tasks.
        resolved: The resolved runs of `plan`.
        index: The request in `plan` to describe.
        locations: The output directories of the task's runs, which are known when no value is missing.

    Returns:
        The help for the task.
    """
    root = resolved[index]
    spec = root.request.spec
    merged: dict[str, tuple[values.Row, list[str]]] = {}
    for i in plan.closure(index):
        owner = resolved[i].request.spec.name
        for row in values.help_rows(resolved[i]):
            if row.name not in merged:
                merged[row.name] = (row, [] if i == index else [owner])
            elif i != index and merged[row.name][1] and owner not in merged[row.name][1]:
                merged[row.name][1].append(owner)
    rows = [
        (
            row.name,
            row.shown,
            row.doc,
            row.status + (f"    (via {', '.join(via)})" if via else ""),
        )
        for row, via in merged.values()
    ]
    outputs = []
    if (any(s.role == ir.Role.OUT for s in root.slots) or spec.outputs.creates) and not root.missing():
        outputs.extend(locations)
    needs = []
    for direct in dict.fromkeys(plan.after[index]):
        below = [resolved[i].request.spec.name for i in plan.closure(direct)[1:]]
        needs.append((resolved[direct].request.spec.name, below))
    return TaskHelp(spec.name, spec.doc, rows, outputs, values.args_names(root), needs)
