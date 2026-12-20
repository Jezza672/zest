"""The commands that stop after loading: the task list and `--help` (wiki Architecture §8)."""

from typing import TYPE_CHECKING

from zest.core import ir, keys
from zest.core.errors import UsageError
from zest.core.ir import TaskSpec
from zest.frontend import values

if TYPE_CHECKING:
    # Invocation imports this module, and the fast path doesn't import the session at run time.
    from zest.session.invocation import Invocation, Plan
    from zest.state.logs import LogRecord


def task_list(specs: dict[str, TaskSpec], show_all: bool) -> list[tuple[str, str, bool]]:
    """(name, one-line description, cached) for each task, in the order the Zestfile defines them. A task is
    marked cached from its declarations: it produces files or is `@cached` or `@test`, and isn't `@always` or `@interactive`."""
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


def shared_parameters(inv: Invocation) -> list[tuple[str, str, str, str]]:
    """The `@parameter`s of the nearest Zestfile as (name, type or choices, description, default)."""
    loaded = inv.nearest_loaded()
    return [tuple(row) for row in values.shared_rows(loaded)] if loaded is not None else []


class TaskHelp:
    """What `--help` shows about one requested task: its name, documentation, parameters, needs and outputs."""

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
        self.name = name
        self.doc = doc
        self.rows = rows  # (name, type or choices, description, status and origin) per parameter
        self.outputs = outputs
        self.args = args  # names of `*args` parameters
        self.needs = needs  # (dependency, what it depends on in turn), nearest first


def task_help(
    inv: Invocation, plan: Plan, resolved: list[values.Resolved], index: int, locations: list[str]
) -> TaskHelp:
    """The parameters of a task and of everything it depends on, each with the task it comes from and
    where its value comes from, the pass-through arguments, the dependency chain and where outputs go.
    `locations` are the output directories of the task's runs, which are known when no value is missing."""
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


def logs_of(inv: Invocation) -> list[tuple[str, list[LogRecord]]]:
    """The log of each requested run, as (the run as shown, its records).

    A run's log is the one of the entry that its output location holds, found through the location's
    manifest, and otherwise the log of the latest run of its parameter assignment, from history.

    Raises:
        UsageError: a requested run has no stored log.
    """
    # Kept off the fast path (J45): zest.state.
    from zest.state import entries, history, layout, logs, manifests

    assert inv.root is not None, "locate() runs before the command"
    state = layout.Layout(inv.root)
    _, graph, _ = inv.expand_graph("sweeps")
    specs = inv.all_specs()
    found = []
    for run_id in graph.requested:
        run = graph.runs[run_id]
        spec = specs[run.task]
        log_id = None
        if spec.kind != ir.Kind.SOURCE:
            for write in inv.run_paths(graph, [run_id], False)[0].writes:
                manifest = manifests.read(state, write.path)
                if manifest is not None and manifest.entry:
                    task_id, _, key = manifest.entry.partition("/")
                    header = entries.read_header(state, task_id, key)
                    log_id = header.log if header is not None else None
                    if log_id is not None:
                        break
            if log_id is None:
                record = history.read(state, spec.id, keys.assignment_digest(run.assignment, run.keyed))
                log_id = record.log if record is not None else None
        records = logs.read_stored(state, log_id) if log_id is not None else None
        if records is None:
            raise UsageError(f"`{spec.name}` has no recorded log\nrun it with `zest {spec.name}`, which records one")
        found.append((spec.name, records))
    return found
