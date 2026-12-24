"""Eviction of cache entries by worth, down to the low-water mark.

See wiki Architecture §6, *Usage, eviction and the tidy-up*, and J35.

An invocation evicts when the size of the cache, entries and logs together, is over `cache-size`. It reads every
entry's header to rank the entries, moves the least worthy to `trash/` by rename, and writes a usage record of
what it removed, so that the totals, and so the next size check, no longer count them. `zest --cache --clear` removes
every entry the same way.
"""

import os
from typing import NamedTuple

from zest.state import atomic, entries, history, logs, usage
from zest.state.layout import Layout
from zest.state.live import Observer

LOW_WATER = 0.8
"""The fraction of `cache-size` that eviction brings the cache down to, so it runs once per fifth of the cache
stored."""
WEEK = 7 * 24 * 3600.0
"""The seconds in which an entry's worth halves."""


class Evicted(NamedTuple):
    """What an eviction or a clear removed."""

    entries: int
    """How many entries were moved to `trash/`."""
    logs: int
    """How many logs were moved to `trash/`."""
    freed: int
    """The bytes the entries and logs were charged."""


def worth(duration: float, size: int, last_used: float, now: float) -> float:
    """Say how much an entry is worth keeping.

    Args:
        duration: How long the entry's run took, in seconds, which is the time it would take to recreate it.
        size: What the entry is charged, in bytes.
        last_used: When the entry was last used, as seconds since the epoch.
        now: The time now, in seconds since the epoch.

    Returns:
        The seconds saved for each byte stored, halved for every week since the last use. An entry used in
        the future counts as used now.
    """
    age = max(0.0, now - last_used)
    return duration / max(size, 1) * 0.5 ** (age / WEEK)


def evict(layout: Layout, observer: Observer, limit: int, invocation: str, now: float) -> Evicted | None:
    """Bring the cache under `limit` when it is over, by removing what is worth least.

    The size is the totals plus the usage records that aren't folded yet, so no entry is read when the cache
    is under the limit. Over it, the order is:

    1. Logs that nothing refers to and that are older than every live invocation, which cost nothing to lose.
    2. Entries, the least worthy first, until the cache is at `LOW_WATER` of the limit.
    3. When it is still over, the logs no entry refers to: those nothing refers to, then the oldest ones only
       history refers to.

    Several invocations may evict at once. Each removal is a rename, so they at most remove a little more
    than needed.

    Args:
        layout: The project's `.zest/`.
        observer: Judges which invocations are alive, which decides what counts as an unreferenced log
            that no writer is about to refer to.
        limit: The `cache-size` setting, in bytes.
        invocation: The invocation's id, which names the usage record of what was removed.
        now: The time now, in seconds since the epoch.

    Returns:
        What was removed; None when the cache is under the limit.

    Raises:
        OSError: The usage record can't be written. What was moved to `trash/` stays there.
    """
    size = usage.cache_size(layout)
    if size <= limit:
        return None
    excess = size - int(limit * LOW_WATER)
    floor = observer.oldest_live_start()
    listed = list(entries.scan(layout))
    stored = _stored_logs(layout)
    held = history.referenced(layout).logs
    kept_logs = {e.header.log for e in listed}

    removed_logs: list[usage.Sized] = []
    removed: list[usage.Sized] = []
    paths: dict[str, str] = {}
    freed = 0
    try:
        for log_id, (stamp, charged) in sorted(stored.items(), key=lambda item: item[1][0]):
            unwanted = log_id not in held and log_id not in kept_logs and (floor is None or stamp < floor)
            if unwanted and _remove(layout, logs.stored_path(layout, log_id)):
                removed_logs.append(usage.Sized(log_id, charged))
                freed += charged

        gone = set()
        for e in sorted(listed, key=lambda e: (worth(e.header.duration, e.header.size, e.used, now), e.used, e.path)):
            if freed >= excess:
                break
            if _remove(layout, e.path):
                name = entries.entry_id(e.task_id, e.key)
                removed.append(usage.Sized(name, e.header.size))
                paths[e.task_id] = e.header.task
                freed += e.header.size
                gone.add(e.path)

        if freed < excess:
            kept_logs = {e.header.log for e in listed if e.path not in gone}
            left = [
                (log_id, *found) for log_id, found in stored.items() if log_id not in {r.name for r in removed_logs}
            ]
            orphans = [(log_id, stamp, charged) for log_id, stamp, charged in left if log_id not in kept_logs]
            order = sorted(orphans, key=lambda item: (item[0] in held, item[1]))
            for log_id, stamp, charged in order:
                if freed >= excess:
                    break
                if log_id not in held and floor is not None and stamp >= floor:
                    continue  # a writer that is still running may be about to refer to it
                if _remove(layout, logs.stored_path(layout, log_id)):
                    removed_logs.append(usage.Sized(log_id, charged))
                    freed += charged
    finally:
        _record(layout, f"{invocation}.evicted", removed, removed_logs, paths)
    return Evicted(len(removed), len(removed_logs), freed)


def clear(layout: Layout, invocation: str) -> Evicted:
    """Remove every cache entry, which is what `zest --cache --clear` does.

    `@modifies` records, the history, the logs and the manifests stay: the guide's `--clear` empties the cache
    and `--log` and `--why` keep answering.

    Args:
        layout: The project's `.zest/`.
        invocation: The invocation's id, which names the usage record of what was removed.

    Returns:
        What was removed; no logs.

    Raises:
        OSError: The usage record can't be written. What was moved to `trash/` stays there.
    """
    removed: list[usage.Sized] = []
    paths: dict[str, str] = {}
    freed = 0
    try:
        for e in entries.scan(layout):
            if _remove(layout, e.path):
                removed.append(usage.Sized(entries.entry_id(e.task_id, e.key), e.header.size))
                paths[e.task_id] = e.header.task
                freed += e.header.size
    finally:
        _record(layout, f"{invocation}.cleared", removed, [], paths)
    return Evicted(len(removed), 0, freed)


def _record(
    layout: Layout, name: str, removed: list[usage.Sized], logs_removed: list[usage.Sized], paths: dict[str, str]
) -> None:
    """Write the usage record of what a removal took out, when it took out anything.

    Args:
        layout: The project's `.zest/`.
        name: The record's name.
        removed: The entries removed.
        logs_removed: The logs removed.
        paths: The full path of each task whose entries were removed, by task id.
    """
    if removed or logs_removed:
        usage.write(
            layout,
            usage.UsageRecord(
                name,
                removed=tuple(removed),
                logs_removed=tuple(logs_removed),
                tasks=usage.tasks_of((r.name for r in removed), paths),
            ),
        )


def _remove(layout: Layout, path: str) -> bool:
    """Move an entry or a log to `trash/`.

    Args:
        layout: The project's `.zest/`.
        path: What to move.

    Returns:
        False when it is already gone, which means another invocation removed it; True when this call moved it.
    """
    try:
        atomic.move_to_trash(layout.trash, path)
    except FileNotFoundError:
        return False
    return True


def _stored_logs(layout: Layout) -> dict[str, tuple[float, int]]:
    """List the stored logs with when each was written and what it is charged.

    Args:
        layout: The project's `.zest/`.

    Returns:
        The modification time and the charged size of each log, by the log's id.
    """
    found = {}
    directory = layout.sub("logs")
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return found
    for name in names:
        if ".tmp-" in name:
            continue
        try:
            info = os.stat(os.path.join(directory, name))
        except FileNotFoundError:
            continue
        found[name] = (info.st_mtime, entries.charged(info.st_size))
    return found
