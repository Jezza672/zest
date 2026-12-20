"""Checks made before anything runs (wiki Architecture §4).

They find structural errors, runs that write the same place, and runs that read what another run writes
without being ordered after it.
"""

import os
from collections.abc import Iterable, Mapping, Sequence
from enum import IntEnum
from typing import Any, NamedTuple

from zest.core.errors import CheckError
from zest.core.graph import Graph
from zest.core.ir import Role, RunId, TaskId, TaskSpec, Write, WriteKind
from zest.core.pathtrie import PathTrie

ERRORS_SHOWN = 5  # check errors listed together


class Reader(IntEnum):
    """What reads the paths of a `RunPaths`: a task, a function source or a static source."""

    TASK = 0
    SOURCE = 1  # a source that is a function
    STATIC = 2  # `source("a.toml", "dir/*.yaml")`


class RunPaths(NamedTuple):
    """What a run writes and reads, for checking it against other runs."""

    run: RunId
    """The id of the run these paths belong to."""
    label: str
    """Names the run in messages: its name and values."""
    name: str
    """The task's name."""
    task: TaskId
    """The task's key."""
    writes: tuple[Write, ...] = ()
    """The paths the run writes."""
    reads: tuple[str, ...] = ()
    """The absolute paths the run reads."""
    kind: Reader = Reader.TASK
    """What reads the paths."""
    values: tuple[tuple[str, bytes], ...] = ()
    """The keyed values behind the run's parameters.

    They tell a hash clash from two runs that differ only in `Unkeyed` values.
    """


def check(graph: Graph, specs: Mapping[TaskId, TaskSpec]) -> list[CheckError]:
    """Find the structural errors of the tasks in a graph.

    A link may only fix or sweep a parameter that its target takes as a value or as an `Interactive` flag. The error names the task that
    declares the link, the parameter and the target.

    Args:
        graph: The graph to check.
        specs: The spec of every task in the graph.

    Returns:
        One error for each bad link; empty when the graph is sound.
    """
    errors: list[CheckError] = []
    for tid in dict.fromkeys(run.task for run in graph.runs.values()):
        spec = specs[tid]
        for link in spec.links:
            names = [name for name, _ in link.fixed] + [e.param for e in link.each]
            for target in link.targets():
                taken = {s.name for s in specs[target].params if s.role in (Role.VALUE, Role.INTERACTIVE)}
                for name in names:
                    if name not in taken:
                        errors.append(
                            CheckError(f"`{spec.name}` fixes `{name}`, which `{specs[target].name}` doesn't take")
                        )
    return errors


def ordered(graph: Graph, a: RunId, b: RunId) -> bool:
    """Say whether one of two runs waits, directly or not, for the other.

    A fan-out that hasn't expanded counts through the runs whose results it waits for.

    Args:
        graph: The graph the runs are in.
        a: One run.
        b: The other run.

    Returns:
        True when `a` waits for `b` or `b` waits for `a`.
    """
    return b in _waits_for(graph, a) or a in _waits_for(graph, b)


def _waits_for(graph: Graph, start: RunId) -> set[RunId]:
    """Find every run that a run waits for, directly or not.

    Args:
        graph: The graph the run is in.
        start: The run.

    Returns:
        The ids of all the runs `start` waits for, not including `start`.
    """
    found: set[RunId] = set()
    todo = [start]
    while todo:
        for edge in graph.edges.get(todo.pop(), ()):
            producers = list(edge.producers)
            if edge.node is not None and edge.node in graph.deferred:
                producers.extend(p for _, p in graph.deferred[edge.node].awaiting)
            for p in producers:
                if p not in found:
                    found.add(p)
                    todo.append(p)
    return found


class AccessSet:
    """The writes and reads of the runs of one invocation, checked as they are added.

    Two runs that write the same path, or one inside the other, conflict. A run that reads a path that another
    run writes, or inside or around it, conflicts too, unless the graph puts one run after the other. Runs can be
    added while the graph grows: a run added later is checked against everything already in the set.
    """

    def __init__(self, graph: Graph) -> None:
        """Start with an empty set.

        Args:
            graph: The graph that decides which runs are ordered.
        """
        self.graph = graph
        self._writes: PathTrie[tuple[RunPaths, Write]] = PathTrie()
        self._reads: PathTrie[RunPaths] = PathTrie()
        self._seen: dict[tuple[str, ...], list[tuple[str, tuple[RunPaths, Write]]]] = {}
        self._held: dict[RunId, list[tuple[PathTrie[Any], str, Any]]] = {}  # per run: (trie, path, owner) it put in

    def forget(self, runs: Iterable[RunId]) -> None:
        """Take everything some runs added out of the set, as when the runs aren't going to be scheduled.

        Args:
            runs: The runs to forget.
        """
        self._seen.clear()
        for run_id in runs:
            for trie, path, owner in self._held.pop(run_id, ()):
                trie.remove(path, owner)

    def add_writes(self, run: RunPaths) -> list[CheckError]:
        """Record what a run writes.

        Args:
            run: The run and its paths.

        Returns:
            The conflicts with writes already recorded, and with reads already recorded that the graph doesn't
            order.
        """
        errors: list[CheckError] = []
        self._seen.clear()
        for write in run.writes:
            owner = (run, write)
            self._held.setdefault(run.run, []).append((self._writes, write.path, owner))
            for path, other in self._writes.add(write.path, owner):
                other_run, other_write = other
                if other_run.run == run.run:
                    continue
                errors.append(_write_conflict(run, write, other_run, other_write, path))
            for path, reader in self._reads.overlaps(write.path):
                if reader.run != run.run and not ordered(self.graph, reader.run, run.run):
                    errors.append(_read_conflict(reader, path, run, write))
        return errors

    def add_reads(self, run: RunPaths) -> list[CheckError]:
        """Record what a run reads.

        Args:
            run: The run and its paths.

        Returns:
            An error for each write by another run that is inside, around or the same as a path `run` reads, and
            that the graph doesn't order before or after `run`.
        """
        errors: list[CheckError] = []
        key = tuple(run.reads)
        found = self._seen.get(key)
        if found is None:
            found = []
            for path in dict.fromkeys(run.reads):
                found.extend((path, hit) for _, hit in self._writes.overlaps(path))
            self._seen[key] = found
        for path in run.reads:
            self._reads.add(path, run)
            self._held.setdefault(run.run, []).append((self._reads, path, run))
        for path, hit in found:
            writer, write = hit
            if writer.run != run.run and not ordered(self.graph, run.run, writer.run):
                errors.append(_read_conflict(run, path, writer, write))
        return errors


def check_access(graph: Graph, runs: Sequence[RunPaths], access: AccessSet | None = None) -> list[CheckError]:
    """Find the errors among some runs: writes that collide, then reads of what another run writes.

    Args:
        graph: The graph the runs are in.
        runs: The runs and their paths.
        access: The set to add the runs to, so that later runs are checked against them. Without it, a new set
            is used and dropped.

    Returns:
        The errors, with all write conflicts before the read conflicts.
    """
    access = AccessSet(graph) if access is None else access
    errors: list[CheckError] = []
    for run in runs:
        errors.extend(access.add_writes(run))
    for run in runs:
        errors.extend(access.add_reads(run))
    return errors


def format_errors(errors: Sequence[CheckError]) -> str:
    """Join error messages into the text shown to the user, each message once.

    At most `ERRORS_SHOWN` are listed, followed by how many more there are.

    Args:
        errors: The errors to show.

    Returns:
        The messages, one per line; empty when there are no errors.
    """
    messages = list(dict.fromkeys(e.args[0] for e in errors))
    shown = messages[:ERRORS_SHOWN]
    if len(messages) > ERRORS_SHOWN:
        shown.append(f"{len(messages) - ERRORS_SHOWN} more problems like these were found")
    return "\n".join(shown)


def _verb(write: Write) -> str:
    """Choose the verb a message uses for a write.

    Args:
        write: The write.

    Returns:
        "creates", "modifies" or "writes", by the kind of the write.
    """
    return {WriteKind.CREATES: "creates", WriteKind.MODIFIES: "modifies"}.get(write.kind, "writes")


_ONE_WRITER = (
    "each path should have exactly one task that writes it, and each parameterisation of a task should write "
    "different paths\ngive one of them a path of its own"
)


def _write_conflict(run: RunPaths, write: Write, other: RunPaths, other_write: Write, path: str) -> CheckError:
    """Build the error for two runs that write the same path, or one inside the other.

    Args:
        run: The run being added.
        write: The write of `run` that overlaps.
        other: The run that is already in the set.
        other_write: The write of `other` that overlaps.
        path: The path of `other_write`.

    Returns:
        The error, with a hint for how to fix it. A hash clash and a pair of runs that differ only in `Unkeyed` values
        get their own wording.
    """
    mine, theirs = write.path, path
    if mine == theirs and run.task == other.task and write.hashed and other_write.hashed and run.values != other.values:
        return CheckError(
            f"a hash clash: `{run.label}` and `{other.label}` have different values, but both would use the "
            f"directory `{mine}`\n"
            "change one of the values, or give the task an output template that tells them apart"
        )
    if mine == theirs and run.task == other.task and run.values == other.values:
        return CheckError(
            f"`{run.label}` and `{other.label}` differ only in `Unkeyed` values, so both would use `{mine}`\n"
            "give them the same value for it, or take it out of `Unkeyed`"
        )
    if mine == theirs and write.kind == WriteKind.MODIFIES and other_write.kind == WriteKind.MODIFIES:
        return CheckError(
            f"`{run.label}` and `{other.label}` both modify `{mine}`, so the result would depend on which ran first, "
            "and each task's record of the file's states assumes it is the only one changing it\n"
            "narrow the patterns of `@modifies` so that no file matches more than one task"
        )
    if mine == theirs:
        return CheckError(
            f"`{run.label}` {_verb(write)} `{mine}`, and `{other.label}` {_verb(other_write)} it too\n{_ONE_WRITER}"
        )
    if mine.startswith(theirs.rstrip("/") + "/"):
        where = f"`{mine}`, which is inside `{theirs}`, a path that `{other.label}` {_verb(other_write)}"
    else:
        where = f"`{mine}`, which contains `{theirs}`, a path that `{other.label}` {_verb(other_write)}"
    return CheckError(f"`{run.label}` {_verb(write)} {where}\n{_ONE_WRITER}")


def _directory(path: str) -> str:
    """Add a trailing `/` to a path that doesn't have one.

    Args:
        path: The path.

    Returns:
        The path with a single trailing `/`.
    """
    return path.rstrip("/") + "/"


def _shown(write: Write) -> str:
    """Spell a written path the way a message names it.

    Args:
        write: The write.

    Returns:
        The path, with a trailing `/` when it is an output directory.
    """
    return _directory(write.path) if write.kind == WriteKind.OUT else write.path


def _relative(path: str, base: str) -> str:
    """Shorten a path to the form an `exclude` pattern that starts at a base uses.

    Args:
        path: The path to shorten.
        base: The directory the patterns start from.

    Returns:
        The path relative to `base`, with `/` separators. A path on another drive is returned as it is.
    """
    try:
        return os.path.relpath(path, base).replace(os.sep, "/")
    except ValueError:
        return path


def _contains(outer: str, inner: str) -> bool:
    """Say whether a path is inside a directory.

    Args:
        outer: The directory.
        inner: The path to test.

    Returns:
        True when `inner` starts with `outer` followed by `/`.
    """
    return inner.startswith(outer.rstrip("/") + "/")


def _read_conflict(reader: RunPaths, path: str, writer: RunPaths, write: Write) -> CheckError:
    """Build the error for a run, or a source function that finished, that reads or returns a written path.

    Args:
        reader: The run that reads.
        path: The path it reads.
        writer: The run that writes, with nothing ordering it against `reader`.
        write: The write of `writer` that overlaps `path`.

    Returns:
        The error, with a hint for how to order the two runs or narrow what the reader reads.
    """
    verb = _verb(write)
    label = f"`{reader.label}`"
    made = f"`{writer.label}` {verb}"
    reads = "returns" if reader.kind == Reader.SOURCE else "reads"
    if _contains(path, write.path) and path != write.path:
        return CheckError(
            f"{label} {reads} the directory `{path}`, which contains `{_shown(write)}`, which {made}, and neither "
            f"depends on the other; Zest can't tell which files a tool reads inside a directory, so "
            f"`{reader.name}` could read those files half-written\n"
            f"give `{reader.name}` only what it reads, such as a narrower directory or a list of files from a "
            f"source, or add `needs({writer.name})` to `{reader.name}` if it should read what `{writer.name}` writes"
        )
    where = f"`{path}`," if path == write.path else f"`{path}`, which is inside `{write.path}`,"
    return CheckError(
        f"{label} {reads} {where} which {made}, and neither depends on the other, so {label} could read it "
        f"before or while `{writer.label}` writes it\n"
        f"add `needs({writer.name})` to `{reader.name}` to put them in order"
    )


def static_source_conflict(
    source: RunPaths, path: str, writer: RunPaths, write: Write, pattern: str, base: str
) -> CheckError:
    """Build the error for a static source whose pattern covers a path that a run writes.

    A static source isn't ordered after anything, so the files it lists can't depend on a task.

    For an output directory the hint is to narrow the pattern or leave the directory out. For a created path
    it also says how to list the files after the task. For a file that a task modifies, leaving it out would
    drop a file the source is meant to list, so the hint is to narrow the pattern or list the files after the task.

    Args:
        source: The static source.
        path: The path its pattern covers.
        writer: The run that writes the path.
        write: The write of `writer` that covers `path`.
        pattern: The source's pattern that reaches `path`.
        base: The directory the source's patterns start from, which paths in the hint are relative to.

    Returns:
        The error, with the hint that fits the kind of write.
    """
    label = f"`{source.label}`"
    shown = _relative(path, base)
    verb = _verb(write)
    if write.kind == WriteKind.OUT:
        leave = _directory(shown)
        return CheckError(
            f"{label} could list files in `{_directory(path)}`, which `{writer.label}` writes: its pattern "
            f"`{pattern}` goes inside it, and a static source isn't ordered after any task\n"
            f"narrow the pattern so it doesn't reach `{leave}`, or leave the directory out with "
            f'`exclude=["{leave}**"]`'
        )
    if write.kind == WriteKind.MODIFIES:
        return CheckError(
            f"{label} could list `{path}`, which `{writer.label}` {verb}: its pattern `{pattern}` matches it, and a "
            f"static source isn't ordered after any task\n"
            f"narrow the pattern so it doesn't reach `{shown}`, or write a `@source` that takes the task "
            f"with `needs({writer.name})` and list the files there, after the task has changed them"
        )
    return CheckError(
        f"{label} could list `{path}`, which `{writer.label}` {verb}: its pattern `{pattern}` matches it, and a "
        f"static source isn't ordered after any task\n"
        f'narrow the pattern or add `exclude=["{shown}"]` if {label} shouldn\'t list it; to list it, write a '
        f"`@source` that takes the task with `needs({writer.name})` and list the files there"
    )
