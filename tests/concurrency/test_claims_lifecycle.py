"""What invocations do when their claims are lost, when they are interrupted and when they fail (wiki Architecture §6,
*Claims*; J30, J31)."""

import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

FAST = {"ZEST_TEST_CLAIM_TIMEOUT": "1.2"}  # a heartbeat every 0.2 seconds


def live_files(project, runs):
    """The heartbeat files in `.zest/live/`: those of runs when `runs` is true, otherwise those of invocations."""
    live = project.root / ".zest" / "live"
    found = [p.name for p in live.iterdir()] if live.exists() else []
    return [name for name in found if ("." in name) is runs]


def claim_files(project):
    return [p for p in project.claims.glob("c-*")] if project.claims.exists() else []


def test_a_run_whose_claim_is_taken_over_stops_writing_within_a_beat(project):
    out = project.root / "lines.txt"
    project.zestfile(f"""
        import time
        from zest import creates, sh
        from zest_testing import record

        @creates("made")
        def build():
            record("ran")
            for i in range(200):
                sh(f"echo {{i}} >> {out}", quiet=True)
                time.sleep(0.05)
            (__import__("pathlib").Path("made")).write_text("done")
    """)
    project.start("build", env=FAST)
    project.wait_for_event("ran")
    project.wait_for(lambda: out.exists() and len(out.read_text().split()) >= 3, "the task's first lines")
    # Another invocation takes the claim over, as it would after judging this holder dead. The thief is a process
    # that is alive, so the holder can't take the claim back.
    thief = subprocess.Popen(["sleep", "60"])
    try:
        (path,) = project.claims.glob("c-*")
        record = json.loads(path.read_text())
        record["id"] = "taken-over"
        record["holder"]["pid"] = thief.pid
        record["holder"]["start"] = -1  # unknown, so the process id alone says the thief is alive
        record["holder"]["beat"] = "thief"
        path.write_text(json.dumps(record))
        time.sleep(1.0)  # five beats; the lines the task writes before it notices are allowed
        lines = len(out.read_text().split())
        time.sleep(1.5)
        assert len(out.read_text().split()) == lines  # nothing is written after the task was stopped
        assert json.loads(path.read_text())["id"] == "taken-over"  # and the thief's claim isn't touched
    finally:
        thief.kill()
        thief.wait()


def test_the_invocation_keeps_a_heartbeat_that_changes_while_it_runs(project):
    project.zestfile("""
        from claims_testing import wait_for_release
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> str:
            record("ran")
            wait_for_release("done")
            return "x"
    """)
    run = project.start("build", env=FAST)
    project.wait_for_event("ran")
    (name,) = live_files(project, runs=False)
    path = project.root / ".zest" / "live" / name
    first = path.read_bytes()
    project.wait_for(lambda: path.read_bytes() != first, "a change of the invocation's heartbeat", timeout=10)
    project.release("done")
    code, _, err = run.wait()
    assert code == 0, err
    assert live_files(project, runs=False) == []


def test_interrupting_the_holder_gives_back_its_claims_and_its_heartbeats(project):
    project.zestfile("""
        from claims_testing import wait_for_release
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> str:
            record("ran")
            wait_for_release("never")
            return "x"
    """)
    holder = project.start("build")
    project.wait_for_event("ran")
    assert claim_files(project) and live_files(project, runs=True)
    holder.interrupt()
    holder.wait(timeout=60)
    project.wait_for(lambda: not claim_files(project), "the claims to be given back", timeout=30)
    assert live_files(project, runs=True) == []
    assert live_files(project, runs=False) == []


def test_interrupting_a_waiter_leaves_the_holder_and_its_claims_alone(project):
    project.zestfile("""
        from claims_testing import wait_for_release
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> str:
            record("ran")
            wait_for_release("done")
            (out / "x.txt").write_text("built")
            return "built"
    """)
    holder = project.start("build")
    project.wait_for_event("ran")
    before = [p.read_text() for p in claim_files(project)]
    waiter = project.start("build")
    project.wait_for(lambda: len(live_files(project, runs=False)) == 2, "the second invocation")
    time.sleep(0.5)  # the waiter leaves nothing on disk that shows it is waiting, so it is given a moment to get there
    waiter.interrupt()
    waiter.wait(timeout=60)
    assert [p.read_text() for p in claim_files(project)] == before
    assert len(live_files(project, runs=False)) == 1
    project.release("done")
    code, _, err = holder.wait()
    assert code == 0, err
    assert claim_files(project) == []


def test_two_cached_tasks_that_write_nothing_run_once_and_plan_says_wait(project):
    project.zestfile("""
        from claims_testing import wait_for_release
        from zest import cached
        from zest_testing import record

        @cached
        def check() -> int:
            record("ran")
            wait_for_release("done")
            return 7
    """)
    holder = project.start("check")
    project.wait_for_event("ran")
    code, out, err = project.run("check", "--plan")
    assert code == 0, err
    assert "wait" in out
    waiter = project.start("check")
    project.wait_for(lambda: len(live_files(project, runs=False)) == 2, "the second invocation")
    project.release("done")
    assert holder.wait()[0] == 0
    assert waiter.wait()[0] == 0
    assert len(project.events("ran")) == 1  # the waiter restored the holder's result


def test_a_task_whose_body_changed_does_not_start_in_a_directory_that_is_still_being_written(project):
    body = textwrap.dedent("""
        from claims_testing import wait_for_release
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> str:
            record("ran", version=VERSION_HERE)
            wait_for_release("first")
            (out / "x.txt").write_text("built")
            return "built"
    """)
    project.zestfile(body.replace("VERSION_HERE", "1"))
    first = project.start("build")
    project.wait_for_event("ran")
    project.zestfile(body.replace("VERSION_HERE", "2"))  # a different body, so a different key, in the same directory
    second = project.start("build")
    project.wait_for(lambda: len(live_files(project, runs=False)) == 2, "the second invocation")
    time.sleep(0.5)  # the second invocation leaves nothing on disk that shows it is waiting
    assert len(project.events("ran")) == 1  # it hasn't started
    project.release("first")
    assert first.wait()[0] == 0
    assert second.wait()[0] == 0
    ran = project.events("ran")
    assert [e["version"] for e in ran] == [1, 2]


def test_two_invocations_of_a_modifies_task_apply_its_change_once(project):
    (project.root / "rtl").mkdir()
    target = project.root / "rtl" / "a.sv"
    target.write_text("module a;\n")
    project.zestfile("""
        from claims_testing import wait_for_release
        from zest import modifies
        from zest_testing import record

        @modifies("rtl/*.sv")
        def append():
            record("ran")
            wait_for_release("done")
            with open("rtl/a.sv", "a") as f:
                f.write("// added\\n")
    """)
    first = project.start("append")
    project.wait_for_event("ran")
    second = project.start("append")
    project.wait_for(lambda: len(live_files(project, runs=False)) == 2, "the second invocation")
    project.release("done")
    assert first.wait()[0] == 0
    assert second.wait()[0] == 0
    assert len(project.events("ran")) == 1
    assert target.read_text() == "module a;\n// added\n"


def test_a_waiter_runs_the_work_itself_when_the_holder_fails(project):
    project.zestfile("""
        import os
        from claims_testing import wait_for_release
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> str:
            record("ran", fail=bool(os.environ.get("FAIL")))
            if os.environ.get("FAIL"):
                wait_for_release("fail")
                raise RuntimeError("the holder's build failed")
            (out / "x.txt").write_text("built")
            return "built"
    """)
    holder = project.start("build", env={"FAIL": "1"})
    project.wait_for_event("ran")
    waiter = project.start("build")
    project.wait_for(lambda: len(live_files(project, runs=False)) == 2, "the second invocation")
    project.release("fail")
    assert holder.wait()[0] != 0
    code, out, err = waiter.wait()
    assert code == 0, (out, err)
    assert [e["fail"] for e in project.events("ran")] == [True, False]


def test_two_always_tasks_do_not_run_at_the_same_time(project):
    project.zestfile("""
        from claims_testing import wait_for_release
        from zest import always, creates
        from zest_testing import record

        @always
        @creates("made.txt")
        def build():
            record("start")
            wait_for_release("first")
            open("made.txt", "w").write("x")
            record("end")
    """)
    first = project.start("build")
    project.wait_for_event("start")
    second = project.start("build")
    project.wait_for(lambda: len(live_files(project, runs=False)) == 2, "the second invocation")
    time.sleep(0.5)  # the second invocation leaves nothing on disk that shows it is waiting
    assert len(project.events("start")) == 1
    project.release("first")
    assert first.wait()[0] == 0
    assert second.wait()[0] == 0
    names = [e["event"] for e in sorted(project.events("start") + project.events("end"), key=lambda e: e["time"])]
    assert names == ["start", "end", "start", "end"]


def test_a_run_goes_on_with_its_claim_when_only_the_invoker_is_killed(project):
    """The worker holds the claim with its own heartbeat, so another invocation waits until the worker is done."""
    project.zestfile("""
        from claims_testing import wait_for_release
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> str:
            record("ran")
            wait_for_release("done")
            (out / "x.txt").write_text("built")
            return "built"
    """)
    first = project.start("build")
    project.wait_for_event("ran")
    os.kill(first.proc.pid, signal.SIGKILL)
    first.proc.communicate()
    second = project.start("build")
    project.wait_for(lambda: len(live_files(project, runs=False)) >= 2, "the second invocation")
    time.sleep(0.5)  # the second invocation leaves nothing on disk that shows it is waiting
    assert len(project.events("ran")) == 1  # the worker is still alive, so its claim is
    project.release("done")
    code, out, err = second.wait(timeout=90)
    assert code == 0, (out, err)
    assert len(project.events("ran")) == 1  # the second invocation restores what the worker stored
