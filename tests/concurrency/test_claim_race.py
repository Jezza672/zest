"""Two claimers that start at the same moment never both hold claims that exclude each other (J31).

Each claimer creates its claim and markers before it looks for the other's, so whichever looks second sees the
first. These tests start two claimers together over and over, with the thread switch interval at its smallest,
for the pairs that matter: paths that nest, a path and a `@modifies` pattern, and two patterns.

The claimers are threads of one process. Claims are made with plain system calls on files, and a thread that is
switched out between two of them is in the same position as another process that runs between them, so threads
reproduce the interleavings; they are far cheaper to start together than processes.
"""

import os
import sys
import threading
import time

import pytest

from zest.state import claims, live
from zest.state.claims import Kind, Taken, Wanted
from zest.state.layout import Layout

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

ROUNDS = 150


@pytest.fixture(autouse=True)
def tight_switching():
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(old)


def holder(name):
    return claims.Holder(f"inv-{name}", f"run-{name}", "/log", (), live.identity(f"inv-{name}"))


def race(layout, first, second):
    """Take `first` and `second` from two threads that start together; give back what was taken."""
    start = threading.Barrier(2)
    outcomes = {}

    def claimer(name, wanted):
        mine = live.Observer(layout)
        start.wait()
        outcomes[name] = claims.take(layout, mine, [wanted], holder(name))

    threads = [threading.Thread(target=claimer, args=(n, w)) for n, w in (("a", first), ("b", second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for outcome in outcomes.values():
        if isinstance(outcome, Taken):
            claims.release(layout, outcome.refs)
    return outcomes["a"], outcomes["b"]


def path(text):
    return Wanted(Kind.PATH, text)


def pattern(text):
    return Wanted(Kind.PATTERN, text)


EXCLUDING = [
    (path("/p/out"), path("/p/out/sub/deep")),
    (path("/p/out/sub/deep"), path("/p/out")),
    (path("/p/out"), path("/p/out")),
    (pattern("/p/rtl/**/*.sv"), path("/p/rtl/gen")),
    (path("/p/rtl/gen"), pattern("/p/rtl/**/*.sv")),
    (pattern("/p/rtl/**/*.sv"), path("/p/rtl")),
    (path("/p"), pattern("/p/rtl/**/*.sv")),
    (path("/p/rtl/a.sv"), pattern("/p/rtl/*.sv")),
    (pattern("/p/rtl/**/*.sv"), pattern("/p/rtl/core/*.sv")),
    (pattern("/p/rtl/core/*.sv"), pattern("/p/rtl/**/*.sv")),
    (pattern("/p/rtl/*.sv"), pattern("/p/rtl/*.svh")),
]


@pytest.mark.parametrize(("first", "second"), EXCLUDING, ids=lambda w: f"{w.kind}:{w.text}")
def test_claims_that_exclude_each_other_are_never_both_held(tmp_path, first, second):
    layout = Layout(str(tmp_path))
    both = 0
    winners = 0
    for _ in range(ROUNDS):
        a, b = race(layout, first, second)
        both += isinstance(a, Taken) and isinstance(b, Taken)
        winners += isinstance(a, Taken) != isinstance(b, Taken)
    assert both == 0
    assert winners > 0  # most rounds have a winner; the ones that don't gave everything back and would try again
    assert not [n for n in os.listdir(layout.claims) if n.startswith("c-")]


NOT_EXCLUDING = [
    (path("/p/a"), path("/p/b")),
    (pattern("/p/rtl/*.sv"), path("/p/rtl/a.txt")),
    (pattern("/p/rtl/**/*.sv"), path("/p/doc")),
    (pattern("/p/rtl/*.sv"), pattern("/p/doc/*.md")),
]


@pytest.mark.parametrize(("first", "second"), NOT_EXCLUDING, ids=lambda w: f"{w.kind}:{w.text}")
def test_claims_that_do_not_exclude_each_other_are_always_both_held(tmp_path, first, second):
    layout = Layout(str(tmp_path))
    for _ in range(ROUNDS):
        a, b = race(layout, first, second)
        assert isinstance(a, Taken) and isinstance(b, Taken)


def test_waiters_that_give_back_and_try_again_each_get_a_turn_and_never_overlap(tmp_path):
    layout = Layout(str(tmp_path))
    inside: list[str] = []
    overlaps = []
    done = []

    def claimer(name, wanted):
        mine = live.Observer(layout)
        for _ in range(500):
            outcome = claims.take(layout, mine, [wanted], holder(name))
            if isinstance(outcome, Taken):
                if inside:
                    overlaps.append((name, list(inside)))
                inside.append(name)
                time.sleep(0.002)  # the work
                inside.remove(name)
                claims.release(layout, outcome.refs)
                done.append(name)
                return
            time.sleep(0.001)

    threads = [
        threading.Thread(target=claimer, args=("a", pattern("/p/rtl/**/*.sv"))),
        threading.Thread(target=claimer, args=("b", path("/p/rtl/gen"))),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(done) == ["a", "b"]  # nobody starved
    assert overlaps == []
