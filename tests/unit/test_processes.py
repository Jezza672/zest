"""Stopping process trees, the local executor's failure messages, and the invocation's helpers."""

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from zest.core.resources import CPUS, Capacity
from zest.exec import procs, scheduler
from zest.exec.executors import local
from zest.platform import PlatformError, adapter
from zest.platform import _posix as posix

ONE_CPU = Capacity({CPUS: 1})


def test_stopping_a_popen_keeps_its_exit_status():
    proc = procs.popen_in_group([sys.executable, "-c", "import time; time.sleep(60)"])
    procs.stop(proc, grace=2.0)
    assert proc.returncode == -signal.SIGTERM


def test_stop_tree_leaves_collecting_a_popen_to_the_popen(tmp_path):
    proc = procs.popen_in_group([sys.executable, "-c", "import time; time.sleep(60)"])
    adapter.stop_tree(proc.pid, 2.0, proc)
    assert proc.poll() == -signal.SIGTERM
    assert proc.wait() == -signal.SIGTERM


def test_stop_tree_sends_nothing_to_a_root_that_is_already_collected(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    sent = []
    monkeypatch.setattr(posix, "_signal", lambda pid, sig, group: sent.append((pid, sig, group)))
    posix.stop_tree(proc.pid, lambda pid: [], 0.1, proc)
    assert sent == []


def test_stop_tree_stops_a_process_that_ignores_sigterm():
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"
    proc = procs.popen_in_group([sys.executable, "-c", code], stdout=subprocess.PIPE)
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == b"up"
    procs.stop(proc, grace=0.2)
    assert proc.returncode == -signal.SIGKILL
    proc.stdout.close()


def test_stop_orphans_stops_children_of_this_process():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        procs.stop_orphans(grace=0.5)
        deadline = time.monotonic() + 5
        while child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child.returncode is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_platform_error_exits_with_code_2():
    assert PlatformError.exit_code == 2


def test_cli_main_reports_a_platform_error_without_a_traceback(monkeypatch, capsys):
    from zest.surfaces import cli

    def fail(argv):
        raise PlatformError("cloning a file isn't supported on Windows")

    monkeypatch.setattr(cli, "_run", fail)
    assert cli.main(["x"]) == 2
    assert "isn't supported on Windows" in capsys.readouterr().err


def test_an_unsupported_platform_is_named():
    code = "import sys; sys.platform = 'plan9'; import zest.platform"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "PlatformError" in result.stderr
    assert "`plan9`" in result.stderr


def test_a_dead_worker_reports_the_end_of_its_error_output(tmp_path):
    from zest.state.layout import Layout

    layout = Layout(str(tmp_path))
    executor = local.LocalExecutor(layout, "inv", str(tmp_path), ONE_CPU, python=sys.executable)
    worker = executor._spawn()
    with open(worker.err_path, "w") as f:
        f.write("x" * 10000 + "\nthe real reason\n")
    worker.proc.kill()
    deadline = time.monotonic() + 5
    ends = []
    from zest.core.ir import Locator
    from zest.exec.executors.base import Handle
    from zest.exec.protocol import TaskRef, WorkItem

    item = WorkItem(
        invocation="inv",
        run="r",
        task=TaskRef("p:t", Locator("p", "m", "t"), ()),
        log=str(tmp_path / "l"),
    )
    worker.handle = Handle(1, item)
    while not ends and time.monotonic() < deadline:
        ends = executor.poll(0.1)
    assert ends and ends[0].envelope is None
    assert ends[0].detail.endswith("the real reason")
    assert len(ends[0].detail) <= local._ERR_TAIL
    assert worker.stdin.closed and worker.stdout.closed
    executor.close(stop=True)


def test_died_message_includes_the_error_output():
    text = scheduler.died_message(1, "ImportError: nope")
    assert "status 1" in text
    assert "ImportError: nope" in text
    assert scheduler.died_message(-9, "") == "the worker was killed by signal 9"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return not _pid_alive(pid)


def _spawn_with_child(body: str) -> tuple[subprocess.Popen, int]:
    """A group leader that starts a long-sleeping child, runs `body`, and prints the child's pid first."""
    code = (
        "import subprocess, sys, os, signal\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print(c.pid, flush=True)\n" + body
    )
    proc = procs.popen_in_group([sys.executable, "-c", code], stdout=subprocess.PIPE)
    assert proc.stdout is not None
    return proc, int(proc.stdout.readline())


def test_stop_stops_a_child_left_by_a_worker_that_exited_normally():
    proc, child = _spawn_with_child("")
    assert proc.stdout is not None
    try:
        proc.wait(timeout=5)
        assert _pid_alive(child)
        procs.stop(proc, grace=1.0)
        assert _wait_gone(child)
    finally:
        if _pid_alive(child):
            os.kill(child, signal.SIGKILL)
        proc.stdout.close()


def test_stop_stops_a_child_left_by_a_worker_that_killed_itself():
    proc, child = _spawn_with_child("os.kill(os.getpid(), signal.SIGKILL)\n")
    assert proc.stdout is not None
    try:
        proc.wait(timeout=5)
        procs.stop(proc, grace=1.0)
        assert _wait_gone(child)
    finally:
        if _pid_alive(child):
            os.kill(child, signal.SIGKILL)
        proc.stdout.close()


def test_stop_stops_a_child_that_ignores_sigterm_after_the_worker_ended():
    body = ""
    code = (
        "import subprocess, sys\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)'])\n"
        "print(c.pid, flush=True)\n" + body
    )
    proc = procs.popen_in_group([sys.executable, "-c", code], stdout=subprocess.PIPE)
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    try:
        proc.wait(timeout=5)
        time.sleep(0.3)  # let the child install its handler
        procs.stop(proc, grace=0.2)
        assert _wait_gone(child)
    finally:
        if _pid_alive(child):
            os.kill(child, signal.SIGKILL)
        proc.stdout.close()


def test_stop_group_sends_nothing_to_an_empty_group_or_its_own_group(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    sent = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: sent.append((pgid, sig)))
    posix.stop_group(os.getpgrp(), 0.1)
    assert sent == []


def test_closing_the_local_executor_stops_a_child_of_an_idle_worker(tmp_path):
    from zest.state.layout import Layout

    pid_file = tmp_path / "child.pid"
    fake = tmp_path / "fake-python"
    fake.write_text(
        f"#!/bin/sh\nsleep 120 &\necho $! > {pid_file}.tmp\nmv {pid_file}.tmp {pid_file}\ncat > /dev/null\n"
    )
    fake.chmod(0o755)
    executor = local.LocalExecutor(Layout(str(tmp_path)), "inv", str(tmp_path), ONE_CPU, python=str(fake))
    executor.prestart()
    deadline = time.monotonic() + 5
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    child = int(pid_file.read_text())
    try:
        assert _pid_alive(child)
        executor.close()
        assert _wait_gone(child)
    finally:
        if _pid_alive(child):
            os.kill(child, signal.SIGKILL)


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_an_interrupt_while_closing_stops_every_worker(tmp_path):
    from zest.state.layout import Layout

    executor = local.LocalExecutor(Layout(str(tmp_path)), "inv", str(tmp_path), ONE_CPU)
    first = executor._spawn()
    second = executor._spawn()
    pids = [first.proc.pid, second.proc.pid]

    def interrupted(timeout=None):
        raise KeyboardInterrupt

    first.proc.wait = interrupted  # type: ignore[method-assign]
    try:
        executor.close()
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("the interrupt should propagate")
    deadline = time.monotonic() + 5
    while not all(_pid_gone(p) for p in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert all(_pid_gone(p) for p in pids)
    assert executor._workers == []


def test_start_replaces_an_idle_worker_that_died(tmp_path):
    from zest.core.ir import Locator
    from zest.exec.protocol import TaskRef, WorkItem
    from zest.state.layout import Layout

    executor = local.LocalExecutor(Layout(str(tmp_path)), "inv", str(tmp_path), ONE_CPU)
    dead = executor._spawn()
    dead_pid = dead.proc.pid

    def broken(data):
        raise BrokenPipeError

    dead.stdin.write = broken  # ty: ignore[missing-slot]
    item = WorkItem(
        invocation="inv",
        run="r",
        task=TaskRef("p:t", Locator("p", "m", "t"), ()),
        log=str(tmp_path / "l"),
    )
    handle = executor.start(item, {})
    assert dead not in executor._workers
    assert len(executor._workers) == 1
    new = executor._workers[0]
    assert new.proc.pid != dead_pid
    assert new.handle is handle
    assert _pid_gone(dead_pid)
    executor.close(stop=True)


def test_closing_the_workspace_removes_the_run_state_when_closing_the_executor_fails(tmp_path, monkeypatch):
    from zest.session import workspace as session_workspace
    from zest.state import live

    steps = []
    stops = []

    class Failing:
        settled = True

        def __init__(self, *args):
            pass

        def prestart(self):
            pass

        def close(self, stop=False):
            steps.append("close")
            stops.append(stop)
            raise KeyboardInterrupt

    monkeypatch.setattr(session_workspace, "LocalExecutor", Failing)
    monkeypatch.setattr(procs, "subreap", lambda: False)
    monkeypatch.setattr(procs, "stop_orphans", lambda *a, **k: steps.append("orphans"))
    monkeypatch.setattr(live, "unregister", lambda token: steps.append("unregister"))
    workspace = session_workspace.Workspace(str(tmp_path), ONE_CPU)
    run_dir = workspace.layout.run_dir(workspace.id)
    try:
        with workspace:
            workspace.executor  # noqa: B018 -- starts the executor
            assert os.path.isdir(run_dir)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("the interrupt should propagate")
    assert steps == ["close", "orphans", "unregister"]
    assert stops == [False]
    assert not os.path.exists(run_dir)


def run_script(code):
    """Run Python code in a process of its own, where halting the children can't reach the test run."""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_halting_stops_the_children_without_collecting_them():
    out = run_script(
        "import subprocess\nfrom zest.exec import procs\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        "procs.halt()\n"
        "print(child.wait())"
    )
    assert int(out) < 0  # the Popen object still has the exit status, so a command it runs doesn't look successful


def test_after_halting_a_command_is_refused_until_the_next_run_resumes():
    out = run_script(
        "from zest.exec import procs\nfrom zest.exec.sh import sh\n"
        "procs.halt()\n"
        "try:\n    sh('echo hi')\nexcept procs.Halted:\n    print('refused', end=' ')\n"
        "procs.resume()\n"
        "print(sh('echo hi', quiet=True).code)"
    )
    assert out == "refused 0"


def test_a_window_lets_another_thread_interrupt_the_task_inside_it_and_nothing_outside():
    window = procs.TaskWindow()
    inside = threading.Event()
    outcome = []

    def task():
        try:
            with window.open():
                inside.set()
                while True:
                    time.sleep(0.005)
        except procs.Halted:
            outcome.append("interrupted")

    window.interrupt()  # nobody is inside yet
    thread = threading.Thread(target=task)
    thread.start()
    assert inside.wait(5)
    window.interrupt()
    thread.join(5)
    assert outcome == ["interrupted"]
    window.interrupt()  # nobody is inside any more


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_process_exists_while_it_runs_or_is_stopped_and_not_once_it_has_exited_even_before_it_is_collected():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert adapter.process_exists(child.pid) is True
        os.kill(child.pid, signal.SIGSTOP)
        assert adapter.process_exists(child.pid) is True  # Ctrl-Z counts as alive
        os.kill(child.pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while adapter.process_exists(child.pid) and time.monotonic() < deadline:
            time.sleep(0.01)  # until it is a zombie, which nobody has collected yet
        assert adapter.process_exists(child.pid) is False
    finally:
        child.kill()
        child.wait()
    assert adapter.process_exists(child.pid) is False


def test_a_task_cannot_swallow_the_stop_with_an_except_exception_handler():
    window = procs.TaskWindow()
    reached = []
    with pytest.raises(procs.Halted), window.open():
        for _ in range(200):
            try:
                window.interrupt()
                time.sleep(0.01)
            except Exception:  # noqa: BLE001, S110 - the retry loop of a task
                pass
            reached.append(1)
    assert len(reached) < 200
