"""The tidy-up of `.zest/`, which runs detached from the invocation that starts it.

See wiki Architecture §6, *Usage, eviction and the tidy-up*, and J35.

An invocation starts a tidy-up when it ends and `due` says so. The tidy-up is the process `python -m zest._tidy`. It
holds a claim on a fixed name, so one runs at a time across invocations, and works through `.zest/` one slice at a
time. A slice is one kind of leftover, and at most `Ages.slice` items of it. It folds the usage records into the
totals, empties `trash/`, and removes:

- manifests of locations that no longer exist, history that hasn't been used for eight weeks, and rescued files
  that are a week old;
- listings, logs and Zestfile snapshots that nothing refers to and that are older than every live invocation, so
  that a writer which has just reused one and hasn't yet written the record that refers to it is protected;
- the heartbeats, run directories and claims of processes that are known to have stopped, by the rules of claims
  (J31). A farm job that outlived its invoker keeps its run directory and claims while its heartbeat changes.

A heartbeat written on another machine can only be judged by watching it for the heartbeat timeout. The tidy-up starts
watching first, does the slices that don't depend on which invocations are alive, and then waits out what is left of
the timeout before the slices that do.
"""

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import NamedTuple

from zest.platform import adapter
from zest.state import atomic, claims, entries, history, layout, live, logs, manifests, records, usage
from zest.state.layout import Layout

TEST_VARIABLE = "ZEST_TEST_TIDY"
"""The environment variable that makes `spawn` wait for the tidy-up to end, so that a test can look at its effects.

It is for Zest's own tests. It isn't a setting and no user documentation mentions it."""

WAIT_VARIABLE = "ZEST_TEST_TIDY_WAIT"
"""The environment variable that sets how many seconds the tidy-up waits for heartbeats from other machines to show
whether they change, instead of the heartbeat timeout.

It is for Zest's own tests. It isn't a setting and no user documentation mentions it."""

NAME = "tidy"
"""The name the tidy-up claims, so that one runs at a time."""
USAGE_RECORDS = 1000
"""How many unfolded usage records make a tidy-up due."""
DAY = 24 * 3600.0


class Ages(NamedTuple):
    """How old things have to be before the tidy-up removes them, and how much one slice does."""

    interval: float = DAY
    """The time after the last tidy-up, or after `.zest/` was created, when the next one is due."""
    history: float = 56 * DAY
    """How long a history file may go unused. Restoring the entry it names, or finding it up to date, is a use."""
    rescued: float = 7 * DAY
    """How long a rescued file is kept."""
    leftover: float = DAY
    """How long a temporary file, a file left by an interrupted write or a claim marker may stay, and how long the
    heartbeat of a process on another machine must have gone unchanged before its claims, run directory and
    heartbeat are removed."""
    run_dir: float = 7 * DAY
    """How long the run directory of an invocation that has ended is kept when no process is known to have
    stopped, because a farm job may still need it."""
    slice: int = 5000
    """How many items one slice removes at most."""


AGES = Ages()
"""The ages that a tidy-up uses unless a test gives others."""


class Tidied(NamedTuple):
    """What a tidy-up did."""

    folded: int
    """How many usage records were folded into the totals."""
    removed: int
    """How many files and directories were removed."""
    complete: bool
    """False when a slice stopped at its limit with more to do, so the next invocation starts another tidy-up."""


def tidied_path(where: Layout) -> str:
    """Find the file that records when the last complete tidy-up finished.

    Args:
        where: The project's `.zest/`.

    Returns:
        The path under `state/`.
    """
    return where.sub("state", "tidied")


def due(where: Layout, now: float, ages: Ages = AGES) -> bool:
    """Say whether a tidy-up should start.

    Args:
        where: The project's `.zest/`.
        now: The time now, in seconds since the epoch.
        ages: The ages; only the interval is used.

    Returns:
        True when more than `USAGE_RECORDS` usage records aren't folded, or a day has passed since the last
        complete tidy-up. Before there has been one, a day counts from when `.zest/` was created.
    """
    if len(usage.unfolded(where)) > USAGE_RECORDS:
        return True
    return now - last_tidied(where) >= ages.interval


def last_tidied(where: Layout) -> float:
    """Find when the last complete tidy-up finished.

    Args:
        where: The project's `.zest/`.

    Returns:
        The time in seconds since the epoch; when `.zest/` was created if there has been no tidy-up.
    """
    f = records.open_record(tidied_path(where))
    if f is None:
        return layout.created_at(where)
    with f:
        try:
            return float(f.read().decode())
        except ValueError:
            return layout.created_at(where)


def spawn(root: str) -> None:
    """Start a tidy-up as a process of its own and return without waiting for it.

    The process leads a new session and has no standard input or output, so a harness that waits for the pipes of
    `zest` to close isn't held open by it.

    Args:
        root: The project root.
    """
    process = subprocess.Popen(
        [sys.executable, "-m", "zest._tidy", root],
        cwd=root,
        **adapter.start_in_group(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    if os.environ.get(TEST_VARIABLE):
        process.wait()


def run_exclusive(root: str, now: float, ages: Ages = AGES) -> Tidied | None:
    """Tidy `.zest/` when no other tidy-up is running, which is what the detached process does.

    Takes the claim on `NAME` with a heartbeat of its own, so another tidy-up sees this one is alive, and gives
    both back when it ends.

    Args:
        root: The project root.
        now: The time now, in seconds since the epoch.
        ages: How old things have to be before they are removed.

    Returns:
        What was done; None when another tidy-up holds the claim.
    """
    where = layout.Layout(root)
    observer = live.Observer(where)
    name = f"{NAME}-{layout.new_invocation_id()}"
    beat_path = live.register(where, name)
    heartbeat = live.Heartbeat(beat_path)
    heartbeat.start()
    try:
        holder = claims.Holder(name, "", "", (), live.identity(name))
        taken = claims.take(where, observer, [claims.Wanted(claims.Kind.KEY, NAME)], holder)
        if isinstance(taken, claims.Held):
            return None
        try:
            done = tidy(where, observer, now, ages)
        finally:
            claims.release(where, taken.refs)
        if done.complete:
            atomic.write_atomic(tidied_path(where), f"{now}\n".encode())
        return done
    finally:
        heartbeat.stop()
        live.unregister(beat_path)


def tidy(where: Layout, observer: live.Observer, now: float, ages: Ages = AGES) -> Tidied:
    """Fold the usage records and remove what is stale, one slice after another.

    The caller holds the claim on `NAME`. The slices that need to know which invocations are alive run after the
    wait for heartbeats from other machines (see the module docstring).

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive.
        now: The time now, in seconds since the epoch.
        ages: How old things have to be before they are removed.

    Returns:
        What was done.
    """
    watched = observer.watch_others()
    started = time.monotonic()
    folded = usage.recover(where) + usage.fold(where)
    removed = 0
    complete = True
    independent = [_trash, _temporary, _interrupted_writes, _history, _rescued]
    dependent = [_manifests, _unreferenced, _run_dirs, _claims, _heartbeats]
    for each in independent:
        count = each(where, observer, now, now, ages)
        removed += count
        complete = complete and count < ages.slice
    if watched:
        time.sleep(max(0.0, float(os.environ.get(WAIT_VARIABLE, observer.timeout)) - (time.monotonic() - started)))
    floor = observer.oldest_live_start()
    floor = now if floor is None else min(floor, now)
    for each in dependent:
        count = each(where, observer, now, floor, ages)
        removed += count
        complete = complete and count < ages.slice
    return Tidied(folded, removed, complete)


def _names(directory: str) -> Iterator[str]:
    """List the files in a directory that aren't being written.

    Args:
        directory: The directory.

    Yields:
        The names of its files; none when it doesn't exist.
    """
    try:
        names = os.listdir(directory)
    except FileNotFoundError, NotADirectoryError:
        return
    for name in names:
        if ".tmp-" not in name:
            yield name


def _delete(path: str) -> bool:
    """Delete a file or a directory with what is in it.

    Args:
        path: What to delete.

    Returns:
        False when it is already gone, or can't be deleted, for example because another process holds it. The
        tidy-up leaves such an item and goes on.
    """
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    except OSError:
        return False
    return True


def _older(path: str, before: float) -> bool:
    """Say whether a file or directory was last written before a time.

    Args:
        path: The file or directory.
        before: The time, in seconds since the epoch.

    Returns:
        True when its modification time is earlier. False when it doesn't exist.
    """
    try:
        return os.stat(path).st_mtime < before
    except FileNotFoundError:
        return False


def _interrupted_writes(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove the files that writes which were interrupted left beside the files they were replacing.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive; not used.
        now: The time now.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How old a file has to be, and how many to remove at most.

    Returns:
        How many were removed.
    """
    removed = 0
    directories = [
        where.sub("state"),
        where.sub("state", "outputs"),
        where.sub("state", "listings"),
        where.sub("state", "tasks"),
        where.sub("logs"),
        os.path.join(where.code, "src"),
        os.path.join(where.code, "digests"),
        where.claims,
        where.sub("rescued"),
        where.sub("usage"),
        where.live,
        *(where.sub("history", task) for task in _names(where.sub("history"))),
    ]
    for directory in directories:
        try:
            names = os.listdir(directory)
        except FileNotFoundError, NotADirectoryError:
            continue
        for name in names:
            if removed >= ages.slice:
                return removed
            path = os.path.join(directory, name)
            if ".tmp-" in name and _older(path, now - ages.leftover):
                removed += _delete(path)
    return removed


def _trash(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Empty `trash/`.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive; not used.
        now: The time now; not used.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How many items to remove at most.

    Returns:
        How many items were removed, at most `ages.slice`.
    """
    removed = 0
    for name in _names(where.trash):
        if removed >= ages.slice:
            break
        removed += _delete(os.path.join(where.trash, name))
    return removed


def _temporary(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove what an invocation that stopped early left under `tmp/`.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive; not used.
        now: The time now.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How old a file has to be, and how many to remove at most.

    Returns:
        How many were removed.
    """
    removed = 0
    for name in _names(where.tmp):
        if removed >= ages.slice:
            break
        path = os.path.join(where.tmp, name)
        if _older(path, now - ages.leftover):
            removed += _delete(path)
    return removed


def _manifests(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove the manifests of output locations that no longer exist.

    A manifest written since the oldest live invocation started stays, because its location may not have been
    created yet.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive; not used.
        now: The time now; not used.
        floor: The start of the oldest live invocation, or `now`.
        ages: How many manifests to remove at most.

    Returns:
        How many were removed.
    """
    removed = 0
    directory = where.sub("state", "outputs")
    for name in _names(directory):
        if removed >= ages.slice:
            break
        path = os.path.join(directory, name)
        location = manifests.recorded_location(path)
        if location is not None and not os.path.lexists(location) and _older(path, floor):
            removed += _delete(path)
    return removed


def _history(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove history files that haven't been used for several weeks.

    A history file is used when a run writes it, and when the entry it names is restored or found up to date.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive; not used.
        now: The time now.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How old a history file has to be, and how many to remove at most.

    Returns:
        How many were removed.
    """
    removed = 0
    cutoff = now - ages.history
    for path in history.files(where):
        if removed >= ages.slice:
            break
        if _older(path, cutoff) and not _entry_used_since(where, path, cutoff):
            removed += _delete(path)
    return removed


def _entry_used_since(where: Layout, path: str, cutoff: float) -> bool:
    """Say whether the entry that a history file names was used after a time.

    Args:
        where: The project's `.zest/`.
        path: The history file.
        cutoff: The time, in seconds since the epoch.

    Returns:
        True when the entry exists and its last use is at or after the cutoff. False when the file names no entry,
        or doesn't parse.
    """
    record = history.read(where, os.path.basename(os.path.dirname(path)), os.path.basename(path))
    if record is None or record.entry is None:
        return False
    task_id, _, key = record.entry.partition("/")
    try:
        return os.stat(entries.entry_path(where, task_id, key)).st_mtime >= cutoff
    except FileNotFoundError:
        return False


def _rescued(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove rescued files that are older than their time.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive; not used.
        now: The time now.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How old a rescued file has to be, and how many to remove at most.

    Returns:
        How many were removed.
    """
    removed = 0
    directory = where.sub("rescued")
    for name in _names(directory):
        if removed >= ages.slice:
            break
        path = os.path.join(directory, name)
        if _older(path, now - ages.rescued):
            removed += _delete(path)
    return removed


def _unreferenced(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove listings, logs and Zestfile snapshots that no entry and no history record refers to.

    Only those written before the oldest live invocation started go, because that invocation may have just
    reused one and not yet written the record that refers to it. A usage record takes the logs that went off the
    totals of the cache.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive; not used.
        now: The time now; not used.
        floor: The start of the oldest live invocation, or `now`.
        ages: How many to remove at most.

    Returns:
        How many were removed.
    """
    held = history.referenced(where)
    logs_wanted = set(held.logs)
    listings = set(held.listings)
    for found in entries.scan(where):
        listings.update(found.header.listings)
        if found.header.log is not None:
            logs_wanted.add(found.header.log)
    removed = 0
    gone: list[usage.Sized] = []
    groups = [
        (where.sub("state", "listings"), listings, ""),
        (where.sub("logs"), logs_wanted, ""),
        (os.path.join(where.code, "src"), held.snapshots, ".py"),
    ]
    try:
        for directory, wanted, suffix in groups:
            for name in _names(directory):
                if removed >= ages.slice:
                    return removed
                path = os.path.join(directory, name)
                if name.removesuffix(suffix) not in wanted and _older(path, floor):
                    charged = logs.charged(where, name) if directory == where.sub("logs") else None
                    if _delete(path):
                        removed += 1
                        if charged is not None:
                            gone.append(usage.Sized(name, charged))
    finally:
        if gone:
            usage.write(where, usage.UsageRecord(f"{layout.new_invocation_id()}.tidied", logs_removed=tuple(gone)))
    return removed


def _run_dirs(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove the run directories of invocations that have ended.

    A directory goes at once when its invocation's heartbeat is there and its process is known to have stopped,
    and no run of it is alive. A process on another machine is known to have stopped when its heartbeat hasn't
    been written for `ages.leftover`. When the invocation left no heartbeat, it ended normally, and a farm job
    may still need the directory; it goes after `ages.run_dir`.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive.
        now: The time now.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How old a directory has to be, and how many to remove at most.

    Returns:
        How many were removed.
    """
    removed = 0
    beats = list(_names(where.live))
    for name in _names(where.runs):
        if removed >= ages.slice:
            break
        if any(
            b == name or b.startswith(f"{name}.") for b in beats if not observer.beat_stopped(b, now - ages.leftover)
        ):
            continue
        path = os.path.join(where.runs, name)
        crashed = name in beats
        if crashed or _older(path, now - ages.run_dir):
            removed += _delete(path)
    return removed


def _claims(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove the claims of processes known to have stopped.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive.
        now: The time now.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How old a claim marker has to be, and how many files to remove at most.

    Returns:
        How many files were removed.
    """
    return claims.sweep(where, observer, ages.slice, now - ages.leftover)


def _heartbeats(where: Layout, observer: live.Observer, now: float, floor: float, ages: Ages) -> int:
    """Remove the heartbeats of processes known to have stopped.

    A heartbeat goes only when it hasn't been written for `ages.leftover`, including one from this machine. A run
    that took over a stopped run's claim compares that run's heartbeat with what it was then, and a heartbeat
    removed meanwhile would make the run discard its result.

    Args:
        where: The project's `.zest/`.
        observer: Judges which processes are alive.
        now: The time now.
        floor: The start of the oldest live invocation, or `now`; not used.
        ages: How old a heartbeat from another machine has to be, and how many to remove at most.

    Returns:
        How many were removed.
    """
    removed = 0
    for name in _names(where.live):
        if removed >= ages.slice:
            break
        path = os.path.join(where.live, name)
        if _older(path, now - ages.leftover) and observer.beat_stopped(name, now - ages.leftover):
            removed += _delete(path)
    return removed
