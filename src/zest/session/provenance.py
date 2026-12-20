"""`--what`: finds the task and parameter values that produced a file or directory (wiki Architecture §8).

The answer comes from the manifest of the output location that holds the path (wiki Architecture §6, *Output
manifests*), the entry or history record that manifest names, and nothing else. No Zestfile is loaded and no task
runs.
"""

import os
from typing import NamedTuple

from zest.core.errors import UsageError
from zest.session.loading import Project, relative, typed_task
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
        UsageError: No output location holds the path, or the path isn't one the run wrote.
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
    zestfile, _, name = manifest.task.rpartition(":")
    return Produced(
        shown, typed_task(project, zestfile, name), tuple(f"{n}={text}" for n, text in _given(layout, manifest))
    )


def _given(layout: Layout, manifest: manifests.Manifest) -> tuple[tuple[str, str], ...]:
    """Find the `name=value` pairs that make the run which wrote a location.

    The history record of the run that stored the entry has every keyed value, including those that no output
    location's hash uses. When a later run of the same parameter assignment replaced it, the entry's header has the
    values behind each output location's hash. The manifest has the values behind its own location's hash.

    Args:
        layout: The project's `.zest/`.
        manifest: The manifest of the output location.

    Returns:
        The (name, text) pairs.
    """
    if manifest.entry is not None:
        task_id, _, key = manifest.entry.partition("/")
        stored = history.storing(layout, task_id, manifest.entry)
        if stored is not None:
            return stored.values
        header = entries.read_header(layout, task_id, key)
        if header is not None:
            return tuple(dict.fromkeys((n, text) for _, triples in header.values for n, _, text in triples))
    return tuple((n, text) for n, _, text in manifest.values)
