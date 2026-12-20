"""`zest __complete WORD...`: tab-completion candidates, one per line (wiki Architecture §8, J43).

The words are the command line after `zest`, the last one being the word under the cursor. A candidate is
a whole word that starts with the one being completed, optionally followed by a tab and a description.
Candidates that contain a newline or a tab are left out. Any failure produces no candidates.
"""

import contextlib
import io
import os
import sys
from typing import TYPE_CHECKING

from zest.core.errors import UsageError
from zest.surfaces import args as argmod

if TYPE_CHECKING:
    # Flag completion doesn't import the session (J43), so these imports are for annotations only.
    from zest.frontend.values import Completable
    from zest.session.loading import Zestfiles
    from zest.surfaces.args import Args


def run(words: list[str]) -> int:
    """Print the completion candidates, one per line, with any description after a tab.

    Args:
        words: The command line after `zest`, the last word being the one under the cursor.

    Returns:
        The exit status, which is always 0.
    """
    try:
        found = candidates(words, os.getcwd())
    except Exception:  # noqa: BLE001 -- completion doesn't show errors to the shell
        found = []
    out = []
    for word, _, description in found:
        if any(c in word for c in "\n\t"):
            continue
        if any(c in description for c in "\n\t"):
            description = ""
        out.append(f"{word}\t{description}" if description else word)
    if out:
        sys.stdout.write("\n".join(out) + "\n")
    return 0


def candidates(words: list[str], cwd: str) -> list[tuple[str, str, str]]:
    """Find the completions of the word under the cursor.

    A word that starts with `-` completes to flags, `key=text` to the choices of the parameter `key` (or
    to files, for a `Path` parameter), and any other word to task names and, for the tasks already
    named, parameter names.

    Args:
        words: The command line after `zest`, the last word being the one under the cursor.
        cwd: The directory `zest` was started in.

    Returns:
        (word, kind, description) tuples, with kind one of `flag`, `task`, `parameter` and `value`.
    """
    current = words[-1] if words else ""
    before = words[:-1]
    if "--" in before:
        return []
    if current.startswith("-"):
        return [
            (flag, "flag", "")
            for flag in argmod.FLAGS
            if flag.startswith(current) and flag.startswith("--") == current.startswith("--")
        ]
    loaded = _load(before, cwd)
    if loaded is None:
        return []
    args, zestfiles = loaded
    # Flag completion returns above, before the Zestfile frontend is imported (J43).
    from zest.session import fastpath

    named = _named(zestfiles, args.tasks)
    if "=" in current:
        key, _, partial = current.partition("=")
        return _values(named, key, partial)
    found = [
        (name, "task", summary)
        for name, summary, _ in fastpath.task_list(zestfiles.default_specs(), False)
        if name.startswith(current)
    ]
    for name, shown in _parameters(named):
        if f"{name}=".startswith(current):
            found.append((f"{name}=", "parameter", shown))
    return found


class _Named:
    """A task the command line has already named, with what completion needs to know about it."""

    __slots__ = ("completable", "name")

    def __init__(self, name: str, completable: list[Completable]) -> None:
        """Record a named task.

        Args:
            name: The task's name.
            completable: The parameters of the task that the command line can set.
        """
        self.name = name
        self.completable = completable


def _load(before: list[str], cwd: str) -> tuple[Args, Zestfiles] | None:
    """Parse the words before the cursor and load the Zestfiles they need.

    Args:
        before: The words before the one under the cursor.
        cwd: The directory `zest` was started in, which a `-C` flag is relative to.

    Returns:
        The parsed words and the loaded Zestfiles; None when there is no Zestfile or the words don't parse.
    """
    # Flag completion needs no project, so it returns before the session is imported (J43).
    from zest.session import loading

    try:
        args = argmod.parse(before)
    except UsageError:
        return None
    directory = args.value("directory")
    if directory is not None:
        os.chdir(os.path.join(cwd, directory))
    try:
        project = loading.locate_project(args, os.getcwd())
    except UsageError:
        return None
    with contextlib.redirect_stdout(io.StringIO()):
        return args, loading.load(project, args, loading.project_settings(project, args))


def _named(zestfiles: Zestfiles, tasks: list[tuple[str | None, str]]) -> list[_Named]:
    """Find the tasks already named on the command line and everything they depend on, with their settable parameters.

    A task that can't be found is left out.

    Args:
        zestfiles: The loaded Zestfiles.
        tasks: The tasks named, as (path or None, task name).

    Returns:
        One entry for each task in the dependency closure of the named tasks.
    """
    # Imported here so that flag completion doesn't load the Zestfile frontend (J43).
    from zest.frontend import values
    from zest.session import graphing

    named = []
    for path, name in tasks:
        try:
            (spec,) = zestfiles.specs_for([(path, name)])
            plan = graphing.expand(zestfiles, [spec])
            for index in plan.closure(plan.roots[0]):
                request = plan.requests[index]
                named.append(
                    _Named(
                        request.spec.name,
                        values.completable(request.loaded, request.decl, request.fixed),
                    )
                )
        except UsageError:
            continue
    return named


def _parameters(named: list[_Named]) -> list[tuple[str, str]]:
    """List the parameters the named tasks take, each once, with its shown type or choices.

    Args:
        named: The tasks already named.

    Returns:
        (name, shown type or choices) pairs, in the order the parameters were first seen.
    """
    seen: dict[str, str] = {}
    for task in named:
        for item in task.completable:
            seen.setdefault(item.name, item.shown)
    return list(seen.items())


def _values(named: list[_Named], key: str, partial: str) -> list[tuple[str, str, str]]:
    """Complete the value of a parameter: its choices, or files for a `Path`.

    Args:
        named: The tasks already named.
        key: The parameter's name, possibly prefixed by a task name.
        partial: The text typed after `=`.

    Returns:
        (`key=value`, "value", "") tuples without duplicates.
    """
    prefix, dot, name = key.rpartition(".")
    found: list[tuple[str, str, str]] = []
    for task in named:
        if dot and task.name != prefix:
            continue
        for item in task.completable:
            if item.name != (name if dot else key):
                continue
            if item.choices is not None:
                found += [(f"{key}={c}", "value", "") for c in item.choices if c.startswith(partial)]
            elif item.is_path:
                found += [(f"{key}={p}", "value", "") for p in _files(partial)]
    return list(dict.fromkeys(found))


def _files(partial: str) -> list[str]:
    """List the files and directories that start with the typed text, written as it was typed.

    Names that start with `.` are listed only when the typed name starts with one.

    Args:
        partial: The text typed after `=`, relative to the current directory.

    Returns:
        The paths, with a trailing `/` on each directory; empty when the directory can't be read.
    """
    directory, _, stem = partial.rpartition("/")
    base = directory + "/" if directory or partial.startswith("/") else ""
    try:
        entries = sorted(os.listdir(directory or ("/" if partial.startswith("/") else ".")))
    except OSError:
        return []
    found = []
    for entry in entries:
        if entry.startswith(stem) and (stem or not entry.startswith(".")):
            path = base + entry
            found.append(path + "/" if os.path.isdir(path) else path)
    return found
