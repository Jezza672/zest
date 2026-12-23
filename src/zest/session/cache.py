"""`zest --cache`: what the cache holds for each task, and `--cache --clear`.

See wiki Architecture §6, *Usage, eviction and the tidy-up*.

Usage comes from the per-task totals and the usage records that aren't folded yet, so no cache entry is read. No
Zestfile task runs.
"""

from typing import NamedTuple

from zest.session.loading import Project, typed_task
from zest.state import evict, layout, tidy, usage
from zest.state.layout import Layout


class TaskUsage(NamedTuple):
    """What the cache holds for one task, and what it has saved."""

    task: str
    """The task as it is typed on the command line, or `logs` for the stored logs."""
    size: int
    """What its entries are charged, in bytes."""
    entries: int
    """How many entries it has."""
    saved: float
    """The seconds its entries have saved by being restored or found up to date."""


class CacheUsage(NamedTuple):
    """The usage of a project's cache."""

    tasks: tuple[TaskUsage, ...]
    """One row for each task that has entries or has saved time, then one for the logs when there are some."""
    total: int
    """What the cache is charged in all, in bytes."""
    limit: int
    """The size the cache is kept under, in bytes."""


def usage_of(project: Project, limit: int) -> CacheUsage:
    """Read what the cache holds for each task.

    Args:
        project: The project the command works in.
        limit: The `cache-size` setting in bytes.

    Returns:
        The usage by task, the tasks in the order of their names, and the total against the limit. A project
        without a `.zest/` has no rows.
    """
    totals = usage.current(Layout(project.root))
    rows = []
    for name, found in totals.items():
        if name == usage.LOGS or not (found.entries or found.saved):
            continue
        zestfile, _, task = found.task.rpartition(":")
        rows.append(TaskUsage(typed_task(project, zestfile, task), found.size, found.entries, found.saved))
    rows.sort(key=lambda row: row.task)
    logs = totals.get(usage.LOGS)
    if logs is not None and logs.entries:
        rows.append(TaskUsage(usage.LOGS, logs.size, logs.entries, 0.0))
    return CacheUsage(tuple(rows), sum(t.size for t in totals.values()), limit)


def clear(project: Project) -> int:
    """Empty the cache: remove every entry.

    The history, the logs, the `@modifies` records and the outputs in output directories stay.

    Args:
        project: The project the command works in.

    Returns:
        How many entries were removed. They are moved to `trash/`, and a tidy-up that deletes them is started.

    Raises:
        OSError: The cache can't be written.
    """
    done = evict.clear(Layout(project.root), layout.new_invocation_id())
    if done.entries:
        tidy.spawn(project.root)
    return done.entries
