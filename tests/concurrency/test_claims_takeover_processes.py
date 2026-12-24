"""Real processes contend for the claim of a holder that died or stopped: one waiter takes it over, and a holder that
comes back finds that its claim was taken (wiki Architecture §6, *Claims*; J30, J31)."""

import json
import sys
import time

import pytest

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
        name = "holder" if holder else "taker"
        (out / "x.txt").write_text(name)
        return name
"""

WAITERS = 4
TIMEOUT = "3"


def written(project):
    """The content of every `x.txt` that `build` wrote."""
    return sorted(p.read_text() for p in (project.root / "zest-out" / "build").glob("*/x.txt"))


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
