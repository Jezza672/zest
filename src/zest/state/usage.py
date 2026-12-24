"""Usage records and per-task totals (wiki Architecture §6, *Usage, eviction and the tidy-up*, and J35).

An invocation writes one usage record when it ends: the entries it used and the time each saved, the entries and
logs it stored with their sizes, and what eviction removed. A record isn't changed after it is written. Nothing
keeps a shared counter. The tidy-up folds the records into the totals of each task, `state/tasks/<task id>`, and
the size of the cache is the totals plus the records that aren't folded yet.

The logs have totals of their own under the name `LOGS`, because a log belongs to no task once the entry that
referred to it is gone.
"""

import json
import os
import uuid
from collections.abc import Iterable
from typing import NamedTuple

from zest.state import atomic, records
from zest.state.layout import Layout

FORMAT = 2
"""The format of a usage record."""
TOTALS_FORMAT = 1
"""The format of a task's totals file, `state/tasks/<task id>`."""
LOGS = "logs"
"""The name the totals of the stored logs go under. A task's id is a hex digest, so it can't be this."""
FOLDING = ".folding-"
"""What a record's name gets, followed by the id of the fold's batch, when a fold claims it."""
BATCH = 500
"""How many records one fold step claims, applies and writes before it goes on to the next."""
KEPT_BATCHES = 16
"""How many batch ids a totals file remembers, so that a batch that stopped partway isn't counted twice."""


class Used(NamedTuple):
    """An entry an invocation restored or found up to date, and the seconds that saved."""

    entry: str
    """The entry's name, `<task id>/<key>`."""
    saved: float


class Added(NamedTuple):
    """An entry an invocation stored."""

    entry: str
    """The entry's name, `<task id>/<key>`."""
    size: int
    """What the entry is charged, in bytes."""
    duration: float
    """How long the run that stored it took, in seconds."""
    ran: bool = True
    """Whether a run made the entry. False for the saved state of the files a `@modifies` task changes, which is
    charged but isn't the result of a run."""


class Sized(NamedTuple):
    """An entry or a log, and what it is charged."""

    name: str
    """The entry's name, `<task id>/<key>`, or the log's id."""
    size: int
    """What it is charged, in bytes."""


class UsageRecord(NamedTuple):
    """What one invocation used, stored and removed."""

    invocation: str
    """The record's name: the invocation's id, or the id with a suffix for a record that only eviction writes."""
    used: tuple[Used, ...] = ()
    """The entries it restored or found up to date."""
    added: tuple[Added, ...] = ()
    """The entries it stored."""
    removed: tuple[Sized, ...] = ()
    """The entries it evicted or cleared."""
    logs_added: tuple[Sized, ...] = ()
    """The logs it stored."""
    logs_removed: tuple[Sized, ...] = ()
    """The logs it evicted."""
    tasks: tuple[tuple[str, str], ...] = ()
    """The task id and full path of every task the record names an entry of, for the totals to show."""


class Totals(NamedTuple):
    """What the cache holds for one task, or for the logs, and what it has saved."""

    task: str
    """The task's full path: its Zestfile's absolute path, a colon and its name. `LOGS` for the logs."""
    size: int = 0
    """What the entries are charged, in bytes."""
    entries: int = 0
    """How many entries there are."""
    saved: float = 0.0
    """The seconds the entries have saved by being restored or found up to date."""
    ran: int = 0
    """How many runs stored an entry."""
    ran_seconds: float = 0.0
    """How long those runs took in all."""
    batches: tuple[str, ...] = ()
    """The ids of the last folds that changed these totals, newest last. A fold that stopped before it finished
    doesn't count a record twice, because the totals say which batches they already hold."""

    @property
    def typical_duration(self) -> float:
        """How long the task usually takes, in seconds; 0 when no run has stored an entry."""
        return self.ran_seconds / self.ran if self.ran else 0.0


def task_of(entry: str) -> str:
    """Find the task an entry belongs to.

    Args:
        entry: The entry's name, `<task id>/<key>`.

    Returns:
        The task's id.
    """
    return entry.partition("/")[0]


def totals_path(layout: Layout, name: str) -> str:
    """Find the totals file of a task.

    Args:
        layout: The project's `.zest/`.
        name: The task's id, or `LOGS`.

    Returns:
        The path under `state/tasks/`.
    """
    return layout.sub("state", "tasks", name)


def write(layout: Layout, record: UsageRecord) -> str:
    """Write the record of an invocation.

    Args:
        layout: The project's `.zest/`.
        record: What to write.

    Returns:
        The record's path.
    """
    directory = layout.sub("usage")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, record.invocation)
    raw = {
        "format": FORMAT,
        "invocation": record.invocation,
        "used": [list(u) for u in record.used],
        "added": [list(a) for a in record.added],
        "removed": [list(r) for r in record.removed],
        "logs_added": [list(n) for n in record.logs_added],
        "logs_removed": [list(n) for n in record.logs_removed],
        "tasks": [list(t) for t in record.tasks],
    }
    atomic.write_atomic(path, json.dumps(raw).encode())
    return path


def read(path: str) -> UsageRecord | None:
    """Read the record of an invocation.

    Args:
        path: The record's file, as `write` returned it.

    Returns:
        The record, or None when the file is missing, its bytes don't parse or it is of another format.
    """
    raw = records.read_json(path, FORMAT)
    if raw is None:
        return None
    return UsageRecord(
        raw["invocation"],
        tuple(Used(e, s) for e, s in raw["used"]),
        tuple(Added(e, int(n), d, r) for e, n, d, r in raw["added"]),
        tuple(Sized(e, int(n)) for e, n in raw["removed"]),
        tuple(Sized(e, int(n)) for e, n in raw["logs_added"]),
        tuple(Sized(e, int(n)) for e, n in raw["logs_removed"]),
        tuple((i, p) for i, p in raw["tasks"]),
    )


def unfolded(layout: Layout) -> list[str]:
    """List the usage records that no fold has claimed.

    Args:
        layout: The project's `.zest/`.

    Returns:
        The paths of the records. A file being written, and a record a fold has claimed, aren't listed.
    """
    try:
        names = os.listdir(layout.sub("usage"))
    except FileNotFoundError:
        return []
    return [layout.sub("usage", n) for n in names if ".tmp-" not in n and FOLDING not in n]


def read_totals(layout: Layout) -> dict[str, Totals]:
    """Read the totals of every task and of the logs.

    Args:
        layout: The project's `.zest/`.

    Returns:
        The totals by task id, and under `LOGS` for the logs. A file that is missing, doesn't parse or has
        another format is left out.
    """
    found = {}
    try:
        names = os.listdir(layout.sub("state", "tasks"))
    except FileNotFoundError:
        return found
    for name in names:
        if ".tmp-" in name:
            continue
        raw = records.read_json(totals_path(layout, name), TOTALS_FORMAT)
        if raw is not None:
            found[name] = Totals(
                raw["task"],
                raw["size"],
                raw["entries"],
                raw["saved"],
                raw["ran"],
                raw["ran_seconds"],
                tuple(raw["batches"]),
            )
    return found


def _write_totals(layout: Layout, name: str, totals: Totals) -> None:
    """Replace the totals file of a task.

    Args:
        layout: The project's `.zest/`.
        name: The task's id, or `LOGS`.
        totals: The totals to write.
    """
    raw = {"format": TOTALS_FORMAT, **totals._asdict(), "typical_duration": totals.typical_duration}
    path = totals_path(layout, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic.write_atomic(path, json.dumps(raw).encode())


def _bump(
    totals: dict[str, Totals],
    name: str,
    task: str,
    size: int = 0,
    entries: int = 0,
    saved: float = 0.0,
    ran: int = 0,
    seconds: float = 0.0,
) -> None:
    """Change one task's totals, which start empty when it has none.

    Sizes and counts may go below zero while records are being added, because a record that removes an entry
    can be applied before the record that stored it; `settled` brings them back to zero afterwards.

    Args:
        totals: The totals by task id, changed in place.
        name: The task's id, or `LOGS`.
        task: The task's full path, kept when the totals have none yet.
        size: Bytes to add to the size.
        entries: Entries to add to the count.
        saved: Seconds to add to the time saved.
        ran: Runs to add to the count of runs.
        seconds: Seconds to add to the time the runs took.
    """
    was = totals.get(name) or Totals(task)
    totals[name] = Totals(
        was.task or task,
        was.size + size,
        was.entries + entries,
        was.saved + saved,
        was.ran + ran,
        was.ran_seconds + seconds,
    )


def settled(totals: Totals) -> Totals:
    """Bring totals that went below zero while records were added back to zero.

    A total is below zero while a record that removes an entry is folded before the record that stored it, or when
    an entry was removed twice, for example by a clear that raced with an eviction.

    Args:
        totals: The totals after every record was added.

    Returns:
        The totals with no negative size or count.
    """
    return totals._replace(size=max(0, totals.size), entries=max(0, totals.entries))


def apply(totals: dict[str, Totals], record: UsageRecord) -> set[str]:
    """Add a usage record to totals.

    Args:
        totals: The totals by task id, changed in place.
        record: The record to take in.

    Returns:
        The names of the totals that changed.
    """
    paths = dict(record.tasks)
    changed = set()
    for entry, saved in record.used:
        task = task_of(entry)
        _bump(totals, task, paths.get(task, ""), saved=saved)
        changed.add(task)
    for entry, size, duration, ran in record.added:
        task = task_of(entry)
        _bump(totals, task, paths.get(task, ""), size=size, entries=1, ran=int(ran), seconds=duration if ran else 0.0)
        changed.add(task)
    for entry, size in record.removed:
        task = task_of(entry)
        _bump(totals, task, paths.get(task, ""), size=-size, entries=-1)
        changed.add(task)
    for _, size in record.logs_added:
        _bump(totals, LOGS, LOGS, size=size, entries=1)
        changed.add(LOGS)
    for _, size in record.logs_removed:
        _bump(totals, LOGS, LOGS, size=-size, entries=-1)
        changed.add(LOGS)
    return changed


def current(layout: Layout) -> dict[str, Totals]:
    """Work out the totals as they are now, with the records that aren't folded yet counted in memory.

    This is what `zest --cache` and the size check read. It reads the totals files, the records that a fold has
    claimed and not finished with, and the records no fold has claimed. It reads no entry and writes nothing.

    Args:
        layout: The project's `.zest/`.

    Returns:
        The totals by task id, and under `LOGS` for the logs.
    """
    totals = read_totals(layout)
    for batch, paths in _claimed_batches(layout).items():
        _merge(totals, batch, _read_all(paths))
    for path in unfolded(layout):
        record = read(path)
        if record is not None:
            apply(totals, record)
    return {name: settled(found) for name, found in totals.items()}


def cache_size(layout: Layout) -> int:
    """Work out what the cache is charged: its entries and its logs.

    Args:
        layout: The project's `.zest/`.

    Returns:
        The size in bytes, from the totals and the records that aren't folded yet.
    """
    return sum(t.size for t in current(layout).values())


def fold(layout: Layout) -> int:
    """Fold the usage records into the totals, a batch of `BATCH` records at a time.

    A batch is claimed by renaming each of its records, so two folds that run at once count each record once. Its
    totals are written, and then its records are removed. A fold that stops before it finishes a batch leaves the
    claimed records, which `recover` finishes and which `current` counts meanwhile. The totals are replaced as a
    whole, so only one fold at a time may run: the tidy-up holds a claim for that. A record that doesn't parse,
    or is of another format, is dropped.

    Args:
        layout: The project's `.zest/`.

    Returns:
        How many records this call claimed.
    """
    totals = read_totals(layout)
    paths = unfolded(layout)
    count = 0
    for start in range(0, len(paths), BATCH):
        batch = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        claimed = []
        for path in paths[start : start + BATCH]:
            mine = f"{path}{FOLDING}{batch}"
            try:
                atomic.fs.rename(path, mine)
            except FileNotFoundError:
                continue  # another fold claimed it first
            claimed.append(mine)
        _finish(layout, totals, batch, claimed)
        count += len(claimed)
    return count


def recover(layout: Layout) -> int:
    """Finish the folds that stopped before they were done with the records they claimed.

    Only the holder of the tidy-up's claim may call this, because it takes every claimed record for the record of
    a fold that has stopped. A batch whose totals were written before the fold stopped isn't counted again.

    Args:
        layout: The project's `.zest/`.

    Returns:
        How many claimed records were taken in.
    """
    totals = read_totals(layout)
    count = 0
    for batch, paths in _claimed_batches(layout).items():
        _finish(layout, totals, batch, paths)
        count += len(paths)
    return count


def _claimed_batches(layout: Layout) -> dict[str, list[str]]:
    """Group the records that a fold claimed and hasn't finished with by the fold's batch.

    Args:
        layout: The project's `.zest/`.

    Returns:
        The paths of the claimed records, by batch id.
    """
    found: dict[str, list[str]] = {}
    try:
        names = os.listdir(layout.sub("usage"))
    except FileNotFoundError:
        return found
    for name in names:
        if FOLDING in name and ".tmp-" not in name:
            found.setdefault(name.rpartition(FOLDING)[2], []).append(layout.sub("usage", name))
    return found


def _read_all(paths: Iterable[str]) -> list[UsageRecord]:
    """Read usage records, leaving out those that are missing or don't parse.

    Args:
        paths: The records' files.

    Returns:
        The records that were read.
    """
    return [record for record in map(read, paths) if record is not None]


def _finish(layout: Layout, totals: dict[str, Totals], batch: str, claimed: list[str]) -> None:
    """Take a batch of claimed records into the totals, write the totals that changed and remove the records.

    Args:
        layout: The project's `.zest/`.
        totals: The totals by task id, changed in place.
        batch: The batch's id.
        claimed: The claimed records' files.
    """
    # The totals are written as they add up, even below zero: a removal can be folded before the record that stored
    # the entry, and only `current` brings what is read back to zero.
    for name in _merge(totals, batch, _read_all(claimed)):
        _write_totals(layout, name, totals[name])
    for path in claimed:
        atomic.fs.unlink(path)


def _merge(totals: dict[str, Totals], batch: str, batch_records: list[UsageRecord]) -> set[str]:
    """Add what a batch of records changed to totals, leaving alone the totals that already hold the batch.

    Args:
        totals: The totals by task id, changed in place.
        batch: The batch's id.
        batch_records: The records of the batch.

    Returns:
        The names of the totals that changed.
    """
    delta: dict[str, Totals] = {}
    for record in batch_records:
        apply(delta, record)
    changed = set()
    for name, change in delta.items():
        was = totals.get(name) or Totals(change.task)
        if batch in was.batches:
            continue
        totals[name] = Totals(
            was.task or change.task,
            was.size + change.size,
            was.entries + change.entries,
            was.saved + change.saved,
            was.ran + change.ran,
            was.ran_seconds + change.ran_seconds,
            (*was.batches, batch)[-KEPT_BATCHES:],
        )
        changed.add(name)
    return changed


def typical_duration(layout: Layout, task_id: str) -> float:
    """Read how long a task usually takes, from its per-task totals.

    The totals file is written by the tidy-up, which folds the usage records into it; until a tidy-up has run, a
    task has none.

    The scheduler orders the runs that are ready by this (wiki Architecture §7, *Scheduler*).

    Args:
        layout: The project's `.zest/`.
        task_id: The task's id.

    Returns:
        The typical duration in seconds; 0 when the task has no totals.
    """
    raw = records.read_json(totals_path(layout, task_id), TOTALS_FORMAT)
    return 0.0 if raw is None else float(raw["typical_duration"])


def tasks_of(entries: Iterable[str], paths: dict[str, str]) -> tuple[tuple[str, str], ...]:
    """Pair the tasks that entries belong to with their full paths, for a usage record.

    Args:
        entries: Entry names, `<task id>/<key>`.
        paths: The full path of each task id that is known.

    Returns:
        One pair for each distinct task of the entries whose path is known, in order of first appearance.
    """
    seen = dict.fromkeys(task_of(e) for e in entries)
    return tuple((task, paths[task]) for task in seen if task in paths)
