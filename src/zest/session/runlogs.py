"""`--log`: the stored log of each requested run (wiki Architecture §8)."""

from zest.core import ir, keys
from zest.core.errors import UsageError
from zest.core.graph import Graph
from zest.session.graphing import run_paths
from zest.session.loading import Zestfiles
from zest.state import entries, history, layout, logs, manifests
from zest.state.logs import LogRecord


def logs_of(zestfiles: Zestfiles, graph: Graph) -> list[tuple[str, list[LogRecord]]]:
    """Find the log of each requested run.

    A run's log is the one of the entry that its output location holds, found through the location's
    manifest, and otherwise the log of the latest run of its parameter assignment, from history.

    Args:
        zestfiles: The loaded Zestfiles.
        graph: The graph of the requested runs.

    Returns:
        For each requested run, the name of its task and the records of its log.

    Raises:
        UsageError: A requested run has no stored log.
    """
    state = layout.Layout(zestfiles.project.root)
    specs = zestfiles.specs
    found = []
    for run_id in graph.requested:
        run = graph.runs[run_id]
        spec = specs[run.task]
        log_id = None
        if spec.kind != ir.Kind.SOURCE:
            for write in run_paths(zestfiles, graph, [run_id], False)[0].writes:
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
