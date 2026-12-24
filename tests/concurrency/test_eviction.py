"""Eviction as processes: an entry evicted while it is restored, and evictions that overlap (wiki Architecture §6,
*Usage, eviction and the tidy-up*; J35)."""

import os
import sys

import concurrency_workers as workers
import pytest

from zest.state import entries, evict, layout, manifests, restore, usage

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

ROUNDS = 25
"""How many times the racing test stores and evicts its entry."""
CACHE_ENTRIES = 60
CACHE_LOGS = 5


def leftovers(lay: layout.Layout) -> list[str]:
    """List what is under `tmp/`, where writers put what they haven't published."""
    return os.listdir(lay.tmp) if os.path.isdir(lay.tmp) else []


def test_an_entry_evicted_while_it_is_restored_is_a_miss_and_leaves_no_torn_file(tmp_path):
    lay = layout.create_root(str(tmp_path / "project"))
    location = str(tmp_path / "out")
    name = workers.store_restorable(lay.root, str(tmp_path / "src"), location)
    reached, evicted = workers.CONTEXT.Event(), workers.CONTEXT.Event()
    (outcome, removed), _ = workers.run_crew(
        [
            (workers.restore_stopping_at_the_second_file, (lay.root, location, reached, evicted)),
            (workers.evictor_after, (lay.root, reached, evicted)),
        ]
    )
    assert outcome == "miss"
    assert removed == evict.Evicted(1, 0, removed.freed) and removed.freed > 0
    copied = workers.check_location(location)
    assert 0 < copied < len(workers.RESTORED), "the file copied before the eviction is whole, the rest is absent"
    made = manifests.read(lay, location)
    assert made is not None and made.entry is None, "the location doesn't claim an entry that it doesn't hold"
    assert leftovers(lay) == []
    assert entries.read(lay, workers.TASK_ID, workers.KEY) is None, "the next lookup is a miss as well"
    assert usage.cache_size(lay) == 0

    workers.store_restorable(lay.root, str(tmp_path / "src"), location)
    found = entries.read(lay, workers.TASK_ID, workers.KEY)
    assert found is not None
    restore.restore(lay, found, "again", name, {})
    assert workers.check_location(location) == len(workers.RESTORED)
    made = manifests.read(lay, location)
    assert made is not None and made.entry == name


def test_restores_that_race_with_evictions_see_a_whole_entry_or_a_miss_and_corrupt_nothing(tmp_path):
    lay = layout.create_root(str(tmp_path / "project"))
    location = str(tmp_path / "out")
    gate = workers.CONTEXT.Barrier(2)
    (removed, seen), _ = workers.run_crew(
        [
            (workers.cycler, (lay.root, str(tmp_path / "src"), location, ROUNDS, gate)),
            (workers.gated_restorer, (lay.root, location, ROUNDS, gate)),
        ]
    )
    assert removed == ROUNDS, "every round's entry was evicted"
    assert seen.hits + seen.misses == ROUNDS
    assert workers.check_location(location) <= len(workers.RESTORED)
    assert leftovers(lay) == []
    assert list(entries.scan(lay)) == []
    assert usage.cache_size(lay) == 0, "the usage records account for every entry stored and evicted"


@pytest.mark.parametrize("attempt", range(3))
def test_two_evictions_at_once_remove_each_entry_once_and_at_least_what_is_needed(tmp_path, attempt):
    lay = layout.create_root(str(tmp_path / "project"))
    cache = workers.fill_cache(lay.root, str(tmp_path / "src"), CACHE_ENTRIES, CACHE_LOGS)
    total = sum(cache.entries.values()) + sum(cache.logs.values())
    assert usage.cache_size(lay) == total
    limit = int(total * 0.9)
    needed = total - int(limit * evict.LOW_WATER)
    biggest = max(cache.entries.values())

    results, _ = workers.run_crew([(workers.evictor, (lay.root, limit))] * 2)
    assert all(found is not None for found in results)

    records = [usage.read(path) for path in usage.unfolded(lay)]
    removed = [r for record in records if record is not None for r in record.removed]
    logs_removed = [r for record in records if record is not None for r in record.logs_removed]
    names = [r.name for r in removed]
    assert len(names) == len(set(names)), "no entry is accounted as removed by two evictions"
    ids = [r.name for r in logs_removed]
    assert len(ids) == len(set(ids)), "no log is accounted as removed by two evictions"

    remaining = {entries.entry_id(e.task_id, e.key): e.header.size for e in entries.scan(lay)}
    assert set(names) == set(cache.entries) - set(remaining), "the records name exactly what left the cache"
    assert all(entries.read(lay, e.task_id, e.key) is not None for e in entries.scan(lay)), "what is left is whole"
    stored_logs = set(os.listdir(lay.sub("logs")))
    assert set(ids) == set(cache.logs) - stored_logs

    freed = sum(r.size for r in removed) + sum(r.size for r in logs_removed)
    assert freed >= needed, "never fewer than needed"
    assert freed <= 2 * (needed + biggest), "at worst each eviction removes what is needed on its own"
    assert remaining, "the cache isn't emptied"
    assert sum(found.freed for found in results if found) == freed

    charged = sum(remaining.values()) + sum(cache.logs[i] for i in stored_logs)
    assert usage.cache_size(lay) == charged, "the totals count what is left and nothing else"
    assert len(os.listdir(lay.trash)) == len(names) + len(ids), "everything removed is in trash/"
    assert leftovers(lay) == []
