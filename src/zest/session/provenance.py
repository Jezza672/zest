"""`--what`: finds the task and parameter values that produced a file or directory (wiki Architecture §8).

The answer comes from the manifest of the output location that holds the path (wiki Architecture §6, *Output
manifests*), the entry or history record that manifest names, and nothing else. No Zestfile is loaded and no task
runs.
"""

import os
from typing import NamedTuple

from zest.core.errors import UsageError
from zest.session.loading import Project, relative
from zest.state import entries, history, manifests
from zest.state.layout import Layout


class Produced(NamedTuple):
    """The task run that produced a path."""

    path: str
    """The path that was asked about, relative to the directory `zest` runs in."""
    task: str
    """The task as it is typed on the command line: its name, or `<directory>:<name>` for a task of another
    Zestfile."""
    given: tuple[str, ...]
    """The `name=value` pairs that make the run, in the form the command line takes them."""


def produced(project: Project, path: str) -> Produced:
    """Find the task run that wrote a file or directory.

    Args:
        project: The project the command works in, whose `.zest/` holds the records.
        path: The file or directory, relative to the directory `zest` runs in or absolute.

    Returns:
        The task and the parameter values behind the output location that holds the path.

    Raises:
        UsageError: No output location holds the path, the path isn't one the run wrote, or the run left no record
            of which task it was.
    """
    layout = Layout(project.root)
    absolute = os.path.abspath(os.path.join(project.cwd, path))
    found = manifests.nearest(layout, absolute)
    if found is None and os.path.realpath(absolute) != absolute:
        absolute = os.path.realpath(absolute)
        found = manifests.nearest(layout, absolute)
    shown = relative(absolute, project.cwd)
    if found is None:
        raise UsageError(
            f"`{shown}` isn't in the output of any task Zest has run\n"
            "give a file or directory that a task wrote, such as one `zest <task> --where` prints"
        )
    location, manifest = found
    if not manifests.covers(location, manifest, absolute):
        raise UsageError(
            f"`{shown}` is in `{relative(location, project.cwd)}`, but the task that wrote that didn't write it\n"
            "give a file or directory that a task wrote"
        )
    if manifest.entry is None:
        raise UsageError(
            f"`{shown}` is in `{relative(location, project.cwd)}`, but the run that wrote it stored nothing that "
            "says which task it was\nrun the task again with `zest <task> --rerun`, which stores it"
        )
    task_id, _, _ = manifest.entry.partition("/")
    stored = history.storing(layout, task_id, manifest.entry)
    full_path = stored.task if stored is not None else _task_path(layout, manifest.entry)
    if full_path is None:
        raise UsageError(
            f"`{shown}` is in `{relative(location, project.cwd)}`, but Zest has no record of the task that wrote it\n"
            "run the task again with `zest <task> --rerun`, which records it"
        )
    zestfile, _, name = full_path.rpartition(":")
    if zestfile == project.zestfile:
        typed = name
    else:
        typed = f"{relative(os.path.dirname(zestfile), project.cwd)}:{name}"
    # The record of the run that stored the entry has every keyed value. The manifest has only those that the
    # location depends on, which are all of them for a location that is named by the default template.
    given = stored.values if stored is not None else tuple((n, text) for n, _, text in manifest.values)
    return Produced(shown, typed, tuple(f"{n}={text}" for n, text in given))


def _task_path(layout: Layout, entry: str) -> str | None:
    """Find the full path of the task that stored an entry.

    The entry's header names it. When the entry has been evicted, the task's latest history record does.

    Args:
        layout: The project's `.zest/`.
        entry: The entry's name, `<task id>/<key>`.

    Returns:
        The task's full path, the absolute Zestfile path, a colon and the task's name; None when neither the
        entry nor history has it.
    """
    task_id, _, key = entry.partition("/")
    header = entries.read_header(layout, task_id, key)
    if header is not None:
        return header.task
    record = history.latest(layout, task_id)
    return record.task if record is not None else None
