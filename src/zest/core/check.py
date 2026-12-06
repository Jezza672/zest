"""Checks before anything runs (architecture.md §4): structural errors, runs that write the same place, and runs
that read what another run writes without being ordered after it."""

from collections import namedtuple
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from zest.core.errors import CheckError
from zest.core.expand import Graph
from zest.core.ir import VALUE, WRITE_CREATES, RunId, TaskId, TaskSpec, Write
from zest.core.pathtrie import PathTrie

# RunPaths.kind: what reads
READER_TASK = 0
READER_SOURCE = 1  # a source that is a function
READER_STATIC = 2  # `source("a.toml", "dir/*.yaml")`

RunPaths = namedtuple("RunPaths", "run label name task writes reads kind values", defaults=((), (), READER_TASK, ()))
ERRORS_SHOWN = 5  # check errors listed together

RunPaths.__doc__ = """What a run writes and reads, as plain data. `label` names the run in messages (its name and
values), `name` is the task's name, `task` is its key, `writes` are `ir.Write`s and `reads` absolute paths.
`values` holds the keyed values behind the run's parameters as (name, bytes) pairs, which tell a hash clash from
two runs that differ only in `Unkeyed` values."""


def check(graph: Graph, specs: Mapping[TaskId, TaskSpec]) -> list[CheckError]:
    """The structural errors of the tasks in `graph`.

    A link may only fix or sweep a parameter that its target takes as a value. The error names the task that
    declares the link, the parameter and the target. Returns an empty list when the graph is sound.
    """
    errors: list[CheckError] = []
    for tid in dict.fromkeys(run.task for run in graph.runs.values()):
        spec = specs[tid]
        for link in spec.links:
            targets = [t for _, t in link.choose.branches] if link.choose else [link.target]
            names = [name for name, _ in link.fixed] + [e.param for e in link.each]
            for target in targets:
                taken = {s.name for s in specs[target].params if s.role == VALUE}
                for name in names:
                    if name not in taken:
                        errors.append(
                            CheckError(f"`{spec.name}` fixes `{name}`, which `{specs[target].name}` doesn't take")
                        )
    return errors


def ordered(graph: Graph, a: RunId, b: RunId) -> bool:
    """Whether the graph has a path between `a` and `b`, in either direction: one waits, directly or not, for
    the other. A fan-out that hasn't expanded counts through the runs whose results it waits for."""
    return b in _waits_for(graph, a) or a in _waits_for(graph, b)


def _waits_for(graph: Graph, start: RunId) -> set[RunId]:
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

    def __init__(self, graph: Graph):
        self.graph = graph
        self._writes: PathTrie[tuple[RunPaths, Write]] = PathTrie()
        self._reads: PathTrie[RunPaths] = PathTrie()
        self._seen: dict[tuple[str, ...], list[tuple[str, tuple[RunPaths, Write]]]] = {}
        self._held: dict[RunId, list[tuple[PathTrie[Any], str, Any]]] = {}  # per run: (trie, path, owner) it put in

    def forget(self, runs: Iterable[RunId]) -> None:
        """Take everything the runs `runs` added out of the set, as when the runs aren't going to be scheduled."""
        self._seen.clear()
        for rid in runs:
            for trie, path, owner in self._held.pop(rid, ()):
                trie.remove(path, owner)

    def add_writes(self, run: RunPaths) -> list[CheckError]:
        """Record what `run` writes. Returns the conflicts with writes already recorded, and with reads
        already recorded that the graph doesn't order."""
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
        """Record what `run` reads. Returns an error for each write by another run that is inside, around or
        the same as a path it reads, and that the graph doesn't order before or after `run`."""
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
    """The errors among `runs`: writes that collide, then reads of what another run writes. The runs are
    added to `access` when it is given, so that later runs are checked against them."""
    access = AccessSet(graph) if access is None else access
    errors: list[CheckError] = []
    for run in runs:
        errors.extend(access.add_writes(run))
    for run in runs:
        errors.extend(access.add_reads(run))
    return errors


def format_errors(errors: Sequence[CheckError]) -> str:
    """The messages of `errors` one after another, each once. At most `ERRORS_SHOWN` are listed, followed by
    how many more there are."""
    messages = list(dict.fromkeys(e.args[0] for e in errors))
    shown = messages[:ERRORS_SHOWN]
    if len(messages) > ERRORS_SHOWN:
        shown.append(f"{len(messages) - ERRORS_SHOWN} more problems like these were found")
    return "\n".join(shown)


def _kind(write: Write) -> str:
    return "creates" if write.kind == WRITE_CREATES else "writes"


_ONE_WRITER = (
    "each path should have exactly one task that writes it, and each parameterisation of a task should write "
    "different paths\ngive one of them a path of its own"
)


def _write_conflict(run: RunPaths, write: Write, other: RunPaths, other_write: Write, path: str) -> CheckError:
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
    if mine == theirs:
        return CheckError(
            f"`{run.label}` {_kind(write)} `{mine}`, and `{other.label}` {_kind(other_write)} it too\n{_ONE_WRITER}"
        )
    if mine.startswith(theirs.rstrip("/") + "/"):
        where = f"`{mine}`, which is inside `{theirs}`, a path that `{other.label}` {_kind(other_write)}"
    else:
        where = f"`{mine}`, which contains `{theirs}`, a path that `{other.label}` {_kind(other_write)}"
    return CheckError(f"`{run.label}` {_kind(write)} {where}\n{_ONE_WRITER}")


def _read_conflict(reader: RunPaths, path: str, writer: RunPaths, write: Write) -> CheckError:
    verb = "creates" if write.kind == WRITE_CREATES else "writes"
    where = f"`{path}`" if path == write.path else f"`{path}`, which overlaps `{write.path}`"
    if reader.kind == READER_STATIC:
        return CheckError(
            f"`{reader.label}` lists {where}, which `{writer.label}` {verb}, but a static source isn't ordered "
            f"after a task\nwrite a `@source` that takes the task with `needs({writer.name})`, and list the files there"
        )
    what = "lists" if reader.kind == READER_SOURCE else "reads"
    return CheckError(
        f"`{reader.label}` {what} {where}, which `{writer.label}` {verb}, and neither depends on the other\n"
        f"add `needs({writer.name})` to `{reader.name}` to put them in order"
    )


def static_source_conflict(source: RunPaths, path: str, writer: RunPaths, write: Write) -> CheckError:
    """The error for a static source `source` whose patterns cover `path`, which the run `writer` writes as
    `write`. A static source isn't ordered after anything, so the files it lists can't depend on a task."""
    return _read_conflict(source._replace(kind=READER_STATIC), path, writer, write)
