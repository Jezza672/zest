"""Invocations that work in one project at once: they split the work, wait for each other and take over from a
holder that died (wiki Architecture §6, *Claims*; J30, J31)."""

import json
import os
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

SWEEP = """
    from claims_testing import wait_for_release
    from zest import each, Out
    from zest_testing import record

    def point(p: int = each(range(4)), *, out: Out) -> int:
        record("ran", p=p)
        wait_for_release(f"point-{p}")
        (out / "x.txt").write_text(str(p))
        return p
"""

HOLD = """
    import os
    from claims_testing import wait_for_release
    from zest import Out
    from zest_testing import record

    def build(*, out: Out) -> str:
        record("ran", hold=bool(os.environ.get("HOLD")))
        if os.environ.get("HOLD"):
            wait_for_release("never")  # the test kills the holder instead
        (out / "x.txt").write_text("built")
        return "built"
"""


def invocations(project):
    """The ids of the invocations that are alive, from their heartbeat files."""
    live = project.root / ".zest" / "live"
    return [p.name for p in live.iterdir() if "." not in p.name] if live.exists() else []


def test_two_invocations_of_one_sweep_split_its_points_and_both_end_with_all_four(project):
    project.zestfile(SWEEP)
    first = project.start("point", "-j", "1")
    project.wait_for_event("ran")
    second = project.start("point", "-j", "1")
    project.wait_for_event("ran", count=2)  # the second invocation found the first point claimed and ran another
    for p in range(4):
        project.release(f"point-{p}")
    code_a, out_a, err_a = first.wait()
    code_b, out_b, err_b = second.wait()
    assert (code_a, code_b) == (0, 0), (err_a, err_b)
    ran = project.events("ran")
    assert sorted(e["p"] for e in ran) == [0, 1, 2, 3]  # each point ran once, in one of the two
    assert len({e["pid"] for e in ran}) == 2  # in two workers, so the invocations shared the work
    for out in (out_a, out_b):
        assert "restored" in out  # what the other invocation ran was restored here
    assert len(list((project.root / "zest-out" / "point").glob("*/x.txt"))) == 4
    assert sorted(p.read_text() for p in (project.root / "zest-out" / "point").glob("*/x.txt")) == ["0", "1", "2", "3"]


def test_a_waiting_invocation_shows_the_output_of_the_run_it_waits_for(project):
    project.zestfile(
        """
        from claims_testing import wait_for_release
        from zest import Out

        def build(*, out: Out) -> str:
            print("hello from the holder", flush=True)
            wait_for_release("shown")
            (out / "x.txt").write_text("built")
            return "built"
    """
    )
    holder = project.start("build")
    project.wait_for(project.claim_records, "the holder's claim")
    waiter = project.start("build")
    project.wait_for(lambda: len(invocations(project)) == 2, "the second invocation")
    time.sleep(1)  # the waiter leaves nothing on disk that shows it is waiting, so it is given a moment to get there
    project.release("shown")
    _, out_h, _ = holder.wait()
    code, out_w, err_w = waiter.wait()
    assert code == 0, err_w
    assert "hello from the holder" in out_h
    assert "hello from the holder" in out_w
    assert "restored" in out_w


def test_the_claim_of_a_holder_killed_with_sigkill_is_taken_over_at_once(project):
    project.zestfile(HOLD)
    holder = project.start("build", env={"HOLD": "1"})
    project.wait_for_event("ran")
    assert project.claim_records()  # the holder's claim, held by a run that has started
    holder.kill()
    holder.wait()
    assert project.claim_records()  # the holder's claim is still there for the take-over to find
    started = time.monotonic()
    code, out, err = project.run("build", timeout=60)  # the default timeout is a minute: this isn't waiting for it
    assert code == 0, (out, err)
    assert time.monotonic() - started < 30
    assert [e["hold"] for e in project.events("ran")] == [True, False]
    assert (project.root / "zest-out" / "build").exists()


def test_the_claim_of_a_holder_on_another_machine_is_taken_over_after_the_timeout(project):
    project.zestfile(HOLD)
    env = {"ZEST_TEST_CLAIM_TIMEOUT": "6"}
    holder = project.start("build", env={"HOLD": "1", **env})
    project.wait_for_event("ran")
    (path,) = [p for p in project.claims.glob("c-*")]
    holder.kill()
    holder.wait()
    assert path.exists()  # the holder's claim is still there for the take-over to find
    # to this machine, the holder now runs on another one: its process can't be asked about
    record = json.loads(path.read_text())
    record["holder"]["boot"] = "another-machine"
    path.write_text(json.dumps(record))
    started = time.monotonic()
    waiter = project.start("build", env=env)
    code, out, err = waiter.wait(timeout=90)
    waited = time.monotonic() - started
    assert code == 0, (out, err)
    assert waited >= 5.5  # it couldn't tell that the holder was gone before the heartbeat had stood still that long
    assert [e["hold"] for e in project.events("ran")] == [True, False]


def test_a_holder_stopped_with_ctrl_z_is_alive_so_its_claim_is_kept_past_the_timeout(project):
    project.zestfile(
        """
        from claims_testing import wait_for_release
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> str:
            record("ran")
            wait_for_release("stopped")
            (out / "x.txt").write_text("built")
            return "built"
    """
    )
    env = {"ZEST_TEST_CLAIM_TIMEOUT": "3"}
    holder = project.start("build", env=env)
    project.wait_for_event("ran")
    waiter = project.start("build", env=env)
    project.wait_for(lambda: len(invocations(project)) == 2, "the second invocation")
    holder.stop()
    time.sleep(6)  # twice the timeout is what is being tested: the heartbeat has stood still, but the process is there
    assert waiter.proc.poll() is None
    holder.resume()
    project.release("stopped")
    code_w, _, err_w = waiter.wait(timeout=90)
    code_h, _, err_h = holder.wait(timeout=90)
    assert (code_h, code_w) == (0, 0), (err_h, err_w)
    assert len(project.events("ran")) == 1  # the waiter restored what the holder made


def test_plan_names_the_holder_and_takes_no_claims(project):
    project.zestfile(HOLD)
    holder = project.start("build", env={"HOLD": "1"})
    project.wait_for_event("ran")
    (record,) = project.claim_records()
    names = sorted(os.listdir(project.claims))
    code, out, err = project.run("build", "--plan")
    assert code == 0, err
    assert "wait" in out
    assert record["holder"]["invocation"] in out
    assert sorted(os.listdir(project.claims)) == names  # nothing was claimed, and nothing was disturbed
    holder.kill()
    holder.wait()


def test_plan_does_not_wait_for_a_claim_that_nobody_holds(project):
    project.zestfile(HOLD)
    code, out, err = project.run("build", "--plan")
    assert code == 0, err
    assert "wait" not in out
    assert not project.claims.exists() or not list(project.claims.iterdir())


def test_a_claim_on_a_modifies_pattern_makes_a_writer_inside_it_wait_but_not_one_outside(project):
    (project.root / "rtl").mkdir()
    (project.root / "rtl" / "a.sv").write_text("module a; endmodule\n")
    project.zestfile(
        """
        from claims_testing import wait_for_release
        from zest import creates, modifies
        from zest_testing import record

        @modifies("rtl/**/*.sv")
        def format_rtl():
            record("ran", what="format")
            wait_for_release("never")  # the test kills the holder instead

        @creates("rtl/generated/pkg.sv")
        def generate_rtl():
            pass

        @creates("docs/readme.md")
        def write_docs():
            pass
    """
    )
    holder = project.start("format_rtl")
    project.wait_for_event("ran")
    code, out, err = project.run("generate_rtl", "write_docs", "--plan")
    assert code == 0, err
    lines = {line.split()[0]: line for line in out.splitlines() if line.strip()}
    assert "wait" in lines["generate_rtl"]
    assert "wait" not in lines["write_docs"]
    holder.kill()
    holder.wait()


def test_the_run_of_a_killed_holder_is_not_blocked_by_its_leftover_markers(project):
    (project.root / "rtl").mkdir()
    (project.root / "rtl" / "a.sv").write_text("module a; endmodule\n")
    project.zestfile(
        """
        import os
        from claims_testing import wait_for_release
        from zest import modifies
        from zest_testing import record

        @modifies("rtl/**/*.sv")
        def format_rtl():
            record("ran", hold=bool(os.environ.get("HOLD")))
            if os.environ.get("HOLD"):
                wait_for_release("never")  # the test kills the holder instead
    """
    )
    holder = project.start("format_rtl", env={"HOLD": "1"})
    project.wait_for_event("ran")
    holder.kill()
    holder.wait()
    assert project.claim_records()  # the holder's claim and its markers are left behind
    code, out, err = project.run("format_rtl", timeout=60)
    assert code == 0, (out, err)
    assert [e["hold"] for e in project.events("ran")] == [True, False]


def test_a_run_that_ends_normally_leaves_no_claim_and_no_heartbeat_of_its_own(project):
    project.zestfile(HOLD)
    code, _, err = project.run("build")
    assert code == 0, err
    assert not list(project.claims.glob("c-*"))
    assert not list((project.root / ".zest" / "live").glob("*.*"))
