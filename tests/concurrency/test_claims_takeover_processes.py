"""Real processes contend for the claim of a holder that died or stopped: one waiter takes it over, and a holder that
comes back finds that its claim was taken (wiki Architecture §6, *Claims*; J30, J31)."""

import json
import os
import sys
import time

import concurrency_workers
import pytest

from zest.state import claims, live
from zest.state.layout import Layout

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

BUILD = """
    import os
    from claims_testing import wait_for_release
    from zest import Out
    from zest_testing import record

    def build(*, out: Out) -> str:
        holder = bool(os.environ.get("HOLD"))
        record("ran", hold=holder)
        if holder:
            wait_for_release("held")
        elif os.environ.get("TAKER_WAITS"):
            wait_for_release("taker")
        name = "holder" if holder else "taker"
        (out / "x.txt").write_text(name)
        return name
"""

WAITERS = 4
TIMEOUT = "3"


def written(project):
    """The content of every `x.txt` that `build` wrote."""
    return sorted(p.read_text() for p in (project.root / "zest-out" / "build").glob("*/x.txt"))


def test_exactly_one_of_many_processes_takes_over_each_claim_of_a_dead_holder(tmp_path):
    processes, rounds = 4, 40
    layout = Layout(str(tmp_path))
    os.makedirs(layout.claims, exist_ok=True)
    gone = concurrency_workers.CONTEXT.Process(target=print)  # a process that has ended, so its holder is dead
    gone.start()
    gone.join()
    assert gone.pid is not None
    dead = live.identity("dead")._replace(pid=gone.pid, start=1)
    for number in range(rounds):
        holder = claims.Holder("dead", "run", "/log", (), dead)
        taken = claims.take(layout, live.Observer(layout), [claims.Wanted(claims.Kind.PATH, f"/p{number}/x")], holder)
        assert isinstance(taken, claims.Taken)
    gates = [concurrency_workers.CONTEXT.Barrier(processes) for _ in range(rounds)]
    results, _ = concurrency_workers.run_crew(
        [(concurrency_workers.claim_taker, (str(tmp_path), rounds, gates))] * processes
    )
    assert [sum(won) for won in zip(*results, strict=True)] == [1] * rounds


def test_exactly_one_of_many_waiters_takes_over_the_claim_of_a_killed_holder(project):
    project.zestfile(BUILD)
    holder = project.start("build", env={"HOLD": "1"})
    project.wait_for_event("ran")
    holder.kill()
    holder.wait()
    assert project.claim_records()  # the dead holder's claim is there for the waiters to find
    waiters = [project.start("build") for _ in range(WAITERS)]
    for waiter in waiters:
        code, out, err = waiter.wait(timeout=90)
        assert code == 0, (out, err)
    assert [e["hold"] for e in project.events("ran")] == [True, False]  # one waiter ran it, the others restored it
    assert written(project) == ["taker"]
    assert not list(project.claims.glob("c-*"))


@pytest.mark.slow
def test_a_holder_that_was_stopped_past_the_timeout_loses_its_claim_and_its_result_is_discarded(project):
    project.zestfile(BUILD)
    env = {"ZEST_TEST_CLAIM_TIMEOUT": TIMEOUT}
    holder = project.start("build", env={"HOLD": "1", **env})
    project.wait_for_event("ran")
    (path,) = project.claims.glob("c-*")
    holder.stop()
    # To this machine, the stopped holder now runs on another one, which can only be judged by its heartbeat.
    record = json.loads(path.read_text())
    record["holder"]["boot"] = "another-machine"
    path.write_text(json.dumps(record))
    started = time.monotonic()
    taker = project.start("build", env=env)
    code, out, err = taker.wait(timeout=90)
    assert code == 0, (out, err)
    assert time.monotonic() - started >= float(TIMEOUT) - 0.5  # it waited for the heartbeat to stand still that long
    assert [e["hold"] for e in project.events("ran")] == [True, False]
    holder.resume()
    time.sleep(2 * float(TIMEOUT))  # the holder notices within a beat that its claim is gone
    project.release("held")
    holder.wait(timeout=90)
    assert written(project) == ["taker"]  # the holder wrote nothing, and its result isn't kept
    code, out, err = project.run("build")
    assert code == 0, (out, err)
    assert len(project.events("ran")) == 2  # the next run restores the taker's result
    assert written(project) == ["taker"]


@pytest.mark.slow
def test_a_run_that_took_over_a_claim_discards_its_result_when_the_stopped_holder_comes_back(project):
    project.zestfile(BUILD)
    env = {"ZEST_TEST_CLAIM_TIMEOUT": TIMEOUT}
    holder = project.start("build", env={"HOLD": "1", **env})
    project.wait_for_event("ran")
    (path,) = project.claims.glob("c-*")
    holder.stop()
    record = json.loads(path.read_text())
    record["holder"]["boot"] = "another-machine"
    path.write_text(json.dumps(record))
    taker = project.start("build", env={"TAKER_WAITS": "1", **env})
    project.wait_for_event("ran", count=2)  # the taker has taken the claim over and is still running its task
    holder.resume()
    time.sleep(2 * float(TIMEOUT))  # the holder's heartbeat starts again, so its claim is not the taker's to keep
    project.release("held")
    project.release("taker")
    code, out, err = taker.wait(timeout=90)
    assert code == 0, (out, err)
    code, out, err = holder.wait(timeout=90)
    assert code == 0, (out, err)
    assert "restored" in out  # the holder ends by restoring the result that the taker stored
    # The taker's first result is discarded and its task runs again; the holder's task doesn't run again.
    assert [e["hold"] for e in project.events("ran")] == [True, False, False]
    assert written(project) == ["taker"]
    code, out, err = project.run("build")
    assert code == 0, (out, err)
    assert len(project.events("ran")) == 3  # the stored result is the taker's second run, which a later run restores
