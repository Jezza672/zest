"""Processes that want random, overlapping, nested and disjoint paths never hold overlapping claims and never wait forever.

Each process repeatedly takes a random set of paths and patterns from a pool in which some nest, some overlap and
some are apart. While it holds them it records them in a ledger, and it checks the ledger for a holder whose claims
exclude its own (wiki Architecture §6, *Claims*).
"""

import os
import sys
import time

import concurrency_workers
import pytest

from zest.state import claims
from zest.state.layout import Layout

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

CLAIMERS = 6
ROUNDS = 25
LIMIT = 60.0


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_claimers_of_random_sets_never_hold_overlapping_claims_and_all_finish(tmp_path, seed):
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    deadline = time.monotonic() + LIMIT
    results, _ = concurrency_workers.run_crew(
        [(concurrency_workers.claimer, (str(tmp_path), str(ledger), seed * 100, ROUNDS, deadline))] * CLAIMERS,
        timeout=LIMIT + 20,
    )
    for result in results:
        assert result["overlaps"] == []
        assert not result["gave_up"]
        assert result["taken"] == ROUNDS
    assert sum(result["waits"] for result in results) > 0  # the pool makes claimers collide, so some had to wait
    assert os.listdir(ledger) == []
    layout = Layout(str(tmp_path))
    assert not [n for n in os.listdir(layout.claims) if n.startswith("c-")]
    for name in os.listdir(layout.claims):
        if name.startswith(("m-", "p-")):
            assert os.listdir(os.path.join(layout.claims, name)) == []  # every marker was removed with its claim


def test_the_written_out_table_of_exclusions_agrees_with_the_claims_module():
    pool = concurrency_workers.POOL
    for i, first in enumerate(pool):
        for j in range(i, len(pool)):
            assert claims.excludes(first, pool[j]) == ((i, j) in concurrency_workers.EXCLUDING), (first, pool[j])
    assert len(concurrency_workers.EXCLUDING) < len(pool) * (len(pool) + 1) // 2  # and some claims are apart
