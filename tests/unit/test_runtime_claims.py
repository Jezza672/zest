"""The job runtime's side of claims: adopting them, checking them, and giving them back (J31)."""

import json
import os
import subprocess
import sys
import textwrap

import pytest

from zest.core import ir
from zest.exec import procs, protocol
from zest.exec.runtime import Runtime
from zest.frontend import importhook
from zest.platform import adapter
from zest.state import claims, entries, layout, live
from zest.state.claims import Kind, Wanted


@pytest.fixture
def stopped(monkeypatch):
    """What the runtime asked to stop: it must not stop this test process's children."""
    calls = []
    monkeypatch.setattr(procs, "halt", lambda *a, **k: calls.append(1))
    return calls


@pytest.fixture
def project(tmp_path, monkeypatch, stopped):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, "0.3")  # a heartbeat every 0.05 seconds
    yield root
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()
    importhook._State.executed.clear()


def watcher(lay):
    return live.Observer(lay)


def hold(lay, text, run="r1"):
    """Take one claim as the invoker does before the job starts."""
    who = live.identity("inv")
    holder = claims.Holder("inv", run, "/log", (), who)
    live.register(lay, "inv")
    outcome = claims.take(lay, watcher(lay), [Wanted(Kind.PATH, text)], holder)
    assert isinstance(outcome, claims.Taken)
    return outcome.refs


def run_item(project, source, refs, **fields):
    path = project / "Zestfile.py"
    path.write_text(textwrap.dedent(source))
    importhook.install(str(project))
    digest = importhook.register(str(path)).digest
    lay = layout.Layout(str(project))
    layout.store_snapshot(lay, digest, path.read_bytes())
    module = importhook.module_name(str(project), str(path))
    item = protocol.WorkItem(
        invocation="inv",
        run="r1",
        task=protocol.TaskRef(
            f"{path}:t", ir.Locator(str(path), module, "t"), (protocol.Snapshot(module, str(path), digest),)
        ),
        log=str(project / "log"),
        claims=tuple(refs),
        **fields,
    )
    return Runtime(str(project)).run(item), lay


def claim_files(lay):
    try:
        return [n for n in os.listdir(lay.claims) if n.startswith("c-")]
    except FileNotFoundError:
        return []


def test_the_job_makes_the_claims_its_own_while_the_task_runs_and_gives_them_back_after(project):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    seen = project / "seen"
    envelope, _ = run_item(
        project,
        f"""
        import json, os
        from zest import sh

        def t():
            for name in os.listdir({str(lay.claims)!r}):
                if name.startswith("c-"):
                    with open(os.path.join({str(lay.claims)!r}, name)) as f:
                        held = json.load(f)["holder"]
            open({str(seen)!r}, "w").write(json.dumps([held["pid"], held["beat"], os.getpid()]))
        """,
        refs,
    )
    assert envelope.status == protocol.Status.OK
    pid, beat, mine = json.loads(seen.read_text())
    assert pid == mine
    assert beat == "inv.r1"
    assert claim_files(lay) == []
    assert live.read_beat(lay, "inv.r1") is None


def test_a_job_whose_claims_were_taken_over_before_it_starts_runs_nothing(project):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    os.unlink(claims.claim_file(lay, Wanted(Kind.PATH, str(project / "out"))))
    other = claims.Holder("other", "r9", "/log", (), live.identity("other"))
    taken = claims.take(lay, watcher(lay), [Wanted(Kind.PATH, str(project / "out"))], other)
    assert isinstance(taken, claims.Taken)
    ran = project / "ran"
    envelope, _ = run_item(project, f"def t():\n    open({str(ran)!r}, 'w').close()\n", refs)
    assert envelope.status == protocol.Status.CANCELLED
    assert envelope.error is not None and envelope.error.type == "ClaimLost"
    assert not ran.exists()
    assert claim_files(lay) == [os.path.basename(claims.claim_file(lay, Wanted(Kind.PATH, str(project / "out"))))]
    assert isinstance(
        claims.take(lay, watcher(lay), [Wanted(Kind.PATH, str(project / "out"))], other._replace(run="r8")),
        claims.Held,
    )  # the one that took it over still holds it


def test_a_task_that_loses_its_claim_while_it_runs_is_stopped_and_stores_nothing(project, stopped):
    lay = layout.Layout(str(project))
    out = str(project / "out")
    refs = hold(lay, out)
    steal = f"""
        import os, time
        from zest.state import claims, live
        lay = {str(lay.zest)!r}
        os.unlink({claims.claim_file(lay, Wanted(Kind.PATH, out))!r})
        who = live.identity("other")
        other = claims.Holder("other", "r9", "/log", (), who)
        from zest.state.layout import Layout
        mine = Layout({str(project)!r})
        claims.take(mine, live.Observer(mine), [claims.Wanted(claims.Kind.PATH, {out!r})], other)
        time.sleep(1.5)
    """
    key = "ab" * 32
    envelope, _ = run_item(
        project,
        f"def t():\n    exec({textwrap.dedent(steal)!r})\n",
        refs,
        cached=True,
        key=key,
    )
    assert envelope.status == protocol.Status.CANCELLED
    assert entries.read(layout.Layout(str(project)), ir.task_id(f"{project / 'Zestfile.py'}:t"), key) is None
    assert stopped  # what the task started was stopped


def test_a_run_that_took_over_discards_its_result_when_the_old_heartbeat_moved(project):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    old = live.identity("old.run")._replace(pid=gone.pid, start=-1)
    live.register(lay, "old.run")
    previous = claims.Previous(old, b"what it was when the claim was taken over")
    refs = tuple(r._replace(previous=(previous,)) for r in refs)
    key = "cd" * 32
    ran = project / "ran"
    envelope, _ = run_item(project, f"def t():\n    open({str(ran)!r}, 'w').close()\n", refs, cached=True, key=key)
    assert ran.exists()  # the task ran; only its result is discarded
    assert envelope.status == protocol.Status.CANCELLED
    assert entries.read(lay, ir.task_id(f"{project / 'Zestfile.py'}:t"), key) is None
    assert claim_files(lay) == []  # the claims were given back so that the run is decided again


def test_a_run_that_took_over_keeps_its_result_when_the_old_heartbeat_did_not_move(project):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    live.register(lay, "old.run")
    who = live.identity("old.run")
    previous = claims.Previous(who, live.read_beat(lay, "old.run"))
    refs = tuple(r._replace(previous=(previous,)) for r in refs)
    envelope, _ = run_item(project, "def t():\n    return 1\n", refs)
    assert envelope.status == protocol.Status.OK
    assert claim_files(lay) == []


def test_abandoning_a_job_gives_its_claims_back(project):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    guard = claims.Guard(lay, refs, "inv", "r1")
    assert guard.adopt(lambda: None) is not None
    claims.abandon()
    assert claim_files(lay) == []


def test_a_job_with_no_claims_makes_no_heartbeat(project):
    envelope, lay = run_item(project, "def t():\n    return 1\n", ())
    assert envelope.status == protocol.Status.OK
    assert not os.path.exists(lay.live) or os.listdir(lay.live) == []


def test_a_task_that_loses_its_claim_is_interrupted_within_a_beat_and_(project, stopped):
    lay = layout.Layout(str(project))
    out = str(project / "out")
    refs = hold(lay, out)
    counted = project / "counted"
    envelope, _ = run_item(
        project,
        f"""
        import os, time
        from zest.state import claims

        def t():
            os.unlink({claims.claim_file(lay, Wanted(Kind.PATH, out))!r})
            for i in range(600):
                time.sleep(0.01)
                with open({str(counted)!r}, "a") as f:
                    f.write("x")
        """,
        refs,
    )
    assert envelope.status == protocol.Status.CANCELLED
    assert len(counted.read_text()) < 300  # a beat is 0.05 seconds; the loop would take six


def test_the_claims_are_given_back_after_the_entry_is_stored(project, monkeypatch):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    order = []
    store, release = Runtime._store, claims.release
    monkeypatch.setattr(Runtime, "_store", lambda self, *a, **k: (order.append("store"), store(self, *a, **k))[1])
    monkeypatch.setattr(claims, "release", lambda *a, **k: (order.append("release"), release(*a, **k))[1])
    envelope, _ = run_item(project, "def t():\n    return 1\n", refs, cached=True, key="ef" * 32)
    assert envelope.status == protocol.Status.OK
    assert order == ["store", "release"]


def test_a_job_that_cannot_read_a_claim_before_it_starts_runs_nothing(project, monkeypatch):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    real = claims._read

    def unreadable(path):
        if os.path.basename(path).startswith("c-"):
            raise OSError(5, "Input/output error")
        return real(path)

    monkeypatch.setattr(claims, "_read", unreadable)
    ran = project / "ran"
    envelope, _ = run_item(project, f"def t():\n    open({str(ran)!r}, 'w').close()\n", refs)
    assert envelope.status == protocol.Status.CANCELLED
    assert not ran.exists()
    assert live.read_beat(lay, "inv.r1") is None


def test_a_run_that_took_over_waits_for_the_old_run_to_stop_before_it_reports(project):
    lay = layout.Layout(str(project))
    refs = hold(lay, str(project / "out"))
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.0)"])
    try:
        who = live.identity("old.run")._replace(pid=old.pid, start=adapter.process_start_time(old.pid))
        live.register(lay, "old.run")
        previous = claims.Previous(who, b"what it was when the claim was taken over")
        refs = tuple(r._replace(previous=(previous,)) for r in refs)
        envelope, _ = run_item(project, "def t():\n    return 1\n", refs)
        assert envelope.status == protocol.Status.CANCELLED
        assert old.poll() is not None  # it was waited for, so deciding the run again can't start it beside the old run
    finally:
        old.kill()
        old.wait()


def test_the_claims_are_checked_once_more_just_before_the_task_starts(project, monkeypatch):
    lay = layout.Layout(str(project))
    out = str(project / "out")
    refs = hold(lay, out)
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, "600")  # no beat comes in time to notice

    def take_over_while_the_run_is_prepared(self, item):
        os.unlink(claims.claim_file(lay, Wanted(Kind.PATH, out)))
        other = claims.Holder("other", "r9", "/log", (), live.identity("other"))
        assert isinstance(claims.take(lay, watcher(lay), [Wanted(Kind.PATH, out)], other), claims.Taken)
        return {}

    monkeypatch.setattr(Runtime, "_scratch", take_over_while_the_run_is_prepared)
    ran = project / "ran"
    envelope, _ = run_item(project, f"def t():\n    open({str(ran)!r}, 'w').close()\n", refs)
    assert envelope.status == protocol.Status.CANCELLED
    assert not ran.exists()


def test_the_claims_are_checked_once_more_when_the_task_has_ended(project, monkeypatch):
    lay = layout.Layout(str(project))
    out = str(project / "out")
    refs = hold(lay, out)
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, "600")  # no beat comes in time to notice
    key = "12" * 32
    envelope, _ = run_item(
        project,
        f"""
        import os
        from zest.state import claims, live
        from zest.state.layout import Layout

        def t():
            lay = Layout({str(project)!r})
            os.unlink(claims.claim_file(lay, claims.Wanted(claims.Kind.PATH, {out!r})))
            other = claims.Holder("other", "r9", "/log", (), live.identity("other"))
            claims.take(lay, live.Observer(lay), [claims.Wanted(claims.Kind.PATH, {out!r})], other)
            return 1
        """,
        refs,
        cached=True,
        key=key,
    )
    assert envelope.status == protocol.Status.CANCELLED
    assert entries.read(layout.Layout(str(project)), ir.task_id(f"{project / 'Zestfile.py'}:t"), key) is None
