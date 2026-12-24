"""Interactive runs: the decision, the walks behind it, the executor route, the terminal capture and the console hold."""

import io
import os
import subprocess
import sys
import textwrap

import pytest

from zest.core import decide, ir
from zest.core.encoding import encode
from zest.core.errors import CheckError
from zest.core.expand import Expander
from zest.core.resources import LOCAL_EXECUTOR, Capacity
from zest.exec import capture, procs
from zest.exec.executors import local as local_module
from zest.exec.executors.interactive import InteractiveJobs
from zest.exec.executors.local import LocalExecutor
from zest.exec.executors.template import TemplateExecutor
from zest.exec.protocol import TaskRef, WorkItem
from zest.frontend.declarations import ExecutorDecl
from zest.session.placement import ExecutorScopes, Placement
from zest.state import logs
from zest.state.layout import Layout
from zest.surfaces.console import Console

# the decision ---------------------------------------------------------------------------------------------


def test_an_interactive_run_with_an_intact_entry_still_runs():
    facts = decide.RunFacts(
        flags=ir.Flag.CACHED | ir.Flag.INTERACTIVE, key=b"k", entry=object(), locations=(decide.LocationState.HOLDS,)
    )
    assert decide.action_for(facts) == decide.Decision(decide.Action.RUN, decide.Reason.INTERACTIVE)


def test_a_dependant_of_an_interactive_run_with_an_intact_entry_still_runs():
    facts = decide.RunFacts(
        flags=ir.Flag.CACHED,
        downstream_of_interactive=True,
        key=b"k",
        entry=object(),
        locations=(decide.LocationState.HOLDS,),
    )
    assert decide.action_for(facts) == decide.Decision(decide.Action.RUN, decide.Reason.DOWNSTREAM_OF_INTERACTIVE)


def test_a_dependant_of_an_interactive_run_runs_before_the_run_it_waits_for_has_finished():
    facts = decide.RunFacts(flags=ir.Flag.CACHED, downstream_of_interactive=True, pending="r1")
    assert decide.action_for(facts) == decide.Decision(decide.Action.RUN, decide.Reason.DOWNSTREAM_OF_INTERACTIVE)


# the walk that finds the dependants -----------------------------------------------------------------------


def spec(name, params=(), links=()):
    return ir.TaskSpec(
        id=ir.task_id(name), full_path=name, locator=ir.Locator("/z/Zestfile.py", "m", name), kind=ir.Kind.TASK,
        flags=ir.Flag(0), name=name, params=tuple(params), links=tuple(links),
    )  # fmt: skip


def needs(name):
    return ir.ParamSlot(name, ir.Role.NEEDS, "", None, True, False)


class Ask:
    def convert(self, task, name, raw):
        return encode(raw)

    def each(self, callback, assignment):
        return [encode(v) for v in range(2)]


def built(specs, requested):
    table = {s.id: s for s in specs}
    graph = Expander(table, {}, Ask())([ir.task_id(r) for r in requested])
    by_name = {table[run.task].name: run_id for run_id, run in graph.runs.items()}
    return graph, table, by_name


def test_dependants_are_the_runs_that_wait_for_a_run_directly_or_through_others():
    specs = [
        spec("ui"),
        spec("report", [needs("u")], [ir.Link("u", ir.task_id("ui"))]),
        spec("final", [needs("r")], [ir.Link("r", ir.task_id("report"))]),
        spec("other"),
    ]
    graph, _, by_name = built(specs, ["final", "other"])
    assert graph.dependants([by_name["ui"]]) == {by_name["report"], by_name["final"]}
    assert graph.dependants([by_name["other"]]) == set()
    assert graph.dependants([by_name["ui"], by_name["report"]]) == {by_name["report"], by_name["final"]}
    assert graph.dependants([]) == set()


# choosing the interactive route -------------------------------------------------------------------------


class WithInteractive:
    def submit(self, command, resources): ...

    def submit_interactive(self, command, resources): ...


def declared(name, interactive=None, farm=None):
    submit = None if farm is not None else "x {command}"
    return ExecutorDecl(name, submit, interactive, farm, None, ())


def runs_on(*names, required=False):
    return ir.TaskSpec(
        id=ir.task_id("t"),
        full_path="/z:t",
        locator=ir.Locator("/z", "m", "t"),
        kind=ir.Kind.TASK,
        flags=ir.Flag.REQUIRED if required else ir.Flag(0),
        name="t",
        runs_on=names,
    )


def placed(chosen=None, **executors):
    return Placement(ExecutorScopes({"/z": executors}, {}, "/z"), Capacity({"cpus": 4}, max_jobs=4), chosen)


def test_an_interactive_run_goes_to_an_executor_with_an_interactive_template():
    farms = {"plain": declared("plain"), "with": declared("with", interactive="y {command}")}
    assert placed(None, **farms).names_for(runs_on("plain", "with"), True) == ("with",)


def test_an_interactive_run_goes_to_a_python_executor_with_submit_interactive():
    farms = {"py": declared("py", farm=WithInteractive())}
    assert placed(None, **farms).names_for(runs_on("py"), True) == ("py",)


def test_an_interactive_run_on_an_executor_without_an_interactive_command_runs_locally():
    assert placed(None, plain=declared("plain")).names_for(runs_on("plain"), True) == (LOCAL_EXECUTOR,)


def test_an_interactive_run_that_requires_an_executor_without_an_interactive_command_is_an_error():
    with pytest.raises(CheckError, match=r"`t` is interactive and runs only on .*plain.*no interactive command"):
        placed(None, plain=declared("plain")).names_for(runs_on("plain", required=True), True)


def test_a_required_interactive_run_may_still_use_local_when_it_is_one_of_its_executors():
    farms = {"plain": declared("plain")}
    assert placed(None, **farms).names_for(runs_on("plain", LOCAL_EXECUTOR, required=True), True) == (LOCAL_EXECUTOR,)


def test_a_batch_run_of_the_same_task_doesnt_need_an_interactive_command():
    assert placed(None, plain=declared("plain")).names_for(runs_on("plain", required=True), False) == ("plain",)


def make_item(interactive):
    return WorkItem(
        invocation="inv",
        run="run-1",
        task=TaskRef("/p/Zestfile.py:job", ir.Locator("/p/Zestfile.py", "m", "job"), ()),
        log="/p/log",
        interactive=interactive,
    )


def test_the_local_executor_gives_an_interactive_item_to_a_job_and_not_to_a_worker(tmp_path, monkeypatch):
    executor = LocalExecutor(Layout(str(tmp_path)), "inv", str(tmp_path), Capacity({"cpus": 1}))
    started = []
    monkeypatch.setattr(InteractiveJobs, "start", lambda self, item, amounts: started.append(item) or "handle")
    monkeypatch.setattr(executor, "_spawn", lambda: pytest.fail("an interactive item started a worker"))
    assert executor.start(make_item(True), {"cpus": 1}) == "handle"
    assert [i.run for i in started] == ["run-1"]


def test_the_local_executor_gives_a_batch_item_to_a_worker(tmp_path, monkeypatch):
    executor = LocalExecutor(Layout(str(tmp_path)), "inv", str(tmp_path), Capacity({"cpus": 1}))
    monkeypatch.setattr(InteractiveJobs, "start", lambda self, item, amounts: pytest.fail("a batch item took a job"))
    spawned = []

    class Fake:
        handle = None
        proc = type("P", (), {"returncode": None})()
        stdin = type("S", (), {"write": lambda self, d: None, "flush": lambda self: None})()

    monkeypatch.setattr(executor, "_spawn", lambda: spawned.append(1) or Fake())
    executor.start(make_item(False), {"cpus": 1})
    assert spawned == [1]


def test_the_local_jobs_are_started_with_the_job_command_and_are_busy_until_they_end(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(
        local_module.InteractiveJobs, "_launch", lambda self, handle, amounts: launched.append(handle.job.command)
    )
    jobs = InteractiveJobs(Capacity({"cpus": 1}), Layout(str(tmp_path)), "inv", str(tmp_path))
    os.makedirs(Layout(str(tmp_path)).run_dir("inv"))
    jobs.start(make_item(True), {"cpus": 1})
    (command,) = launched
    assert command[1:3] == ("-m", "zest._job")
    assert jobs.name == LOCAL_EXECUTOR and jobs.busy


def test_the_local_jobs_start_the_command_with_the_invokers_input_and_output(tmp_path, monkeypatch):
    started = []

    def popen(argv, **kwargs):
        started.append((argv, kwargs))
        raise OSError("not started")

    monkeypatch.setattr(procs, "popen_in_group", popen)
    jobs = InteractiveJobs(Capacity({"cpus": 1}), Layout(str(tmp_path)), "inv", str(tmp_path))
    os.makedirs(Layout(str(tmp_path)).run_dir("inv"))
    handle = jobs.start(make_item(True), {"cpus": 1})
    ((argv, kwargs),) = started
    assert argv[:2] == ["/bin/sh", "-c"] and "zest._job" in argv[2]
    assert not {"stdin", "stdout", "stderr"} & kwargs.keys(), "the job inherits the invoker's terminal"
    assert handle.terminal


def test_a_template_executor_without_an_interactive_command_gives_the_job_no_terminal(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(procs, "popen_in_group", lambda argv, **kwargs: started.append(kwargs) or pytest.fail("x"))
    farm = TemplateExecutor(
        "farm", "true # {command}", None, Capacity({"cpus": 1}), Layout(str(tmp_path)), "inv", str(tmp_path)
    )
    os.makedirs(Layout(str(tmp_path)).run_dir("inv"))
    with pytest.raises(pytest.fail.Exception):
        farm.start(make_item(True), {"cpus": 1})
    assert started[0]["stdin"] == subprocess.DEVNULL


def test_the_local_executor_isnt_settled_while_an_interactive_job_may_still_run(tmp_path, monkeypatch):
    executor = LocalExecutor(Layout(str(tmp_path)), "inv", str(tmp_path), Capacity({"cpus": 1}))
    assert executor.settled
    monkeypatch.setattr(local_module.InteractiveJobs, "_launch", lambda self, handle, amounts: None)
    os.makedirs(Layout(str(tmp_path)).run_dir("inv"))
    handle = executor.start(make_item(True), {"cpus": 1})
    assert not executor.settled
    executor.cancel(handle)
    assert not executor.settled, "a cancelled job may run on until it sees the cancel marker"


# how a run is captured ------------------------------------------------------------------------------------


def test_a_batch_run_gets_a_plain_capture(tmp_path):
    cap = capture.capture_for(str(tmp_path / "log"), False)
    assert type(cap) is capture.Capture and not cap.no_input


def test_an_interactive_run_with_a_terminal_gets_a_terminal_capture(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "has_terminal", lambda: True)
    assert isinstance(capture.capture_for(str(tmp_path / "log"), True), capture.TerminalCapture)


def test_an_interactive_run_without_a_terminal_gets_a_capture_with_no_input(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "has_terminal", lambda: False)
    cap = capture.capture_for(str(tmp_path / "log"), True)
    assert type(cap) is capture.Capture and cap.no_input


def run_in_terminal(script, tmp_path, typed=b""):
    """Run a script with a pseudo-terminal as its standard input, output and error; return its output and status."""
    import pty  # not on Windows

    (tmp_path / "script.py").write_text(textwrap.dedent(script))
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, str(tmp_path / "script.py"), str(tmp_path / "log")],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    if typed:
        os.write(master, typed)
    shown = b""
    while True:
        try:
            data = os.read(master, 65536)
        except OSError:
            break
        if not data:
            break
        shown += data
    status = proc.wait(timeout=30)
    os.close(master)
    return shown.replace(b"\r", b""), status


def test_a_terminal_capture_gives_the_task_a_terminal_and_copies_what_is_shown_into_the_log(tmp_path):
    shown, status = run_in_terminal(
        """
        import os, subprocess, sys
        from zest.exec import capture, procs
        with capture.TerminalCapture(sys.argv[1]):
            print("stdin", os.isatty(0), "stdout", os.isatty(1), "stderr", os.isatty(2), flush=True)
            subprocess.run(["sh", "-c", "echo from-child"], check=True)
        print("after", flush=True)
        """,
        tmp_path,
    )
    assert status == 0
    assert b"stdin True stdout True stderr True" in shown and b"from-child" in shown and b"after" in shown
    log = b"".join(r.data for r in logs.parse((tmp_path / "log").read_bytes())[0])
    assert b"stdin True stdout True stderr True" in log and b"from-child" in log
    assert b"after" not in log


def test_a_terminal_capture_passes_what_the_user_types_to_the_task(tmp_path):
    shown, status = run_in_terminal(
        """
        import sys
        from zest.exec import capture, procs
        with capture.TerminalCapture(sys.argv[1]):
            print("answer:", input(), flush=True)
        """,
        tmp_path,
        typed=b"blue\n",
    )
    assert status == 0 and b"answer: blue" in shown


def test_a_terminal_capture_gives_the_task_the_size_of_the_users_terminal(tmp_path):
    (tmp_path / "script.py").write_text(
        textwrap.dedent(
            """
            import os, sys
            from zest.exec import capture, procs
            with capture.TerminalCapture(sys.argv[1]):
                print("size", tuple(os.get_terminal_size(0)), flush=True)
            """
        )
    )
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 31, 97, 0, 0))
    proc = subprocess.Popen(
        [sys.executable, str(tmp_path / "script.py"), str(tmp_path / "log")], stdin=slave, stdout=slave, stderr=slave
    )
    os.close(slave)
    shown = b""
    while True:
        try:
            data = os.read(master, 65536)
        except OSError:
            break
        if not data:
            break
        shown += data
    proc.wait(timeout=30)
    os.close(master)
    assert b"size (97, 31)" in shown


def test_a_capture_with_no_input_makes_a_program_that_reads_input_see_end_of_file(tmp_path):
    (tmp_path / "script.py").write_text(
        textwrap.dedent(
            """
            import sys
            from zest.exec import capture, procs
            with capture.Capture(sys.argv[1], no_input=True):
                data = sys.stdin.read()
            print("read", repr(data))
            """
        )
    )
    done = subprocess.run(
        [sys.executable, str(tmp_path / "script.py"), str(tmp_path / "log")],
        input=b"typed\n",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0 and b"read ''" in done.stdout


def test_sh_in_a_terminal_run_gives_a_command_that_isnt_quiet_the_terminal_and_pipes_a_quiet_one(tmp_path):
    shown, status = run_in_terminal(
        """
        import sys
        from zest.exec import capture
        from zest.exec.sh import sh
        with capture.TerminalCapture(sys.argv[1]):
            loud = sh("[ -t 0 ] && [ -t 1 ] && echo loud-tty || echo loud-pipe")
            quiet = sh("[ -t 1 ] && echo quiet-tty || echo quiet-pipe", quiet=True)
            print("loud", repr(loud.out), "quiet", repr(quiet.out), flush=True)
        """,
        tmp_path,
    )
    assert status == 0
    assert b"loud-tty\n" in shown and b"quiet-pipe\n" not in shown, "a quiet command's output isn't shown"
    assert b"loud '' quiet 'quiet-pipe\\n'" in shown
    log = b"".join(r.data for r in logs.parse((tmp_path / "log").read_bytes())[0])
    assert b"loud-tty" in log and b"quiet-pipe" in log


def test_sh_in_a_terminal_run_reads_what_the_user_types(tmp_path):
    shown, status = run_in_terminal(
        """
        import sys
        from zest.exec import capture
        from zest.exec.sh import sh
        with capture.TerminalCapture(sys.argv[1]):
            sh("read word; echo got-$word")
        """,
        tmp_path,
        typed=b"blue\n",
    )
    assert status == 0 and b"got-blue" in shown


def test_sh_in_a_terminal_run_raises_for_a_failing_command_and_runs_a_shell_without_a_shebang_line(tmp_path):
    (tmp_path / "plain-shell").write_text('eval "$2"\n')
    (tmp_path / "plain-shell").chmod(0o755)
    shown, status = run_in_terminal(
        f"""
        import sys
        from zest.exec import capture
        from zest.exec.sh import ShError, sh
        with capture.TerminalCapture(sys.argv[1]):
            sh("echo via-plain-shell", shell={str(tmp_path / "plain-shell")!r})
            try:
                sh("exit 3")
            except ShError as e:
                print("failed", e.result.code, flush=True)
        """,
        tmp_path,
    )
    assert status == 0 and b"via-plain-shell" in shown and b"failed 3" in shown


# the console holds output while an interactive run has the terminal -----------------------------------------


def test_the_console_holds_everything_back_until_the_interactive_run_ends():
    out, err = io.StringIO(), io.StringIO()
    console = Console(out, err)
    console.run_started("ui", "ui", (), True, terminal=True)
    console.warning("careful")
    console.text("other output\n")
    console.restored("dep", 0.0, 1.0)
    assert out.getvalue() == "" and err.getvalue() == ""
    console.run_ended("ui", False)
    assert "other output" in out.getvalue() and "dep  restored" in out.getvalue()
    assert err.getvalue() == "warning: careful\n"
    assert out.getvalue().index("other output") < out.getvalue().index("dep  restored")


def test_the_console_doesnt_show_the_output_the_interactive_run_put_on_the_terminal_itself():
    out, err = io.StringIO(), io.StringIO()
    console = Console(out, err)
    console.run_started("ui", "ui", (), True, terminal=True)
    console.record("ui", logs.LogRecord(logs.LogKind.STDOUT, 0.0, b"UI-OUTPUT\n"))
    console.run_ended("ui", False)
    assert "UI-OUTPUT" not in out.getvalue()


def test_the_console_shows_the_output_of_an_interactive_run_that_has_no_terminal():
    out, err = io.StringIO(), io.StringIO()
    console = Console(out, err)
    console.run_started("ui", "ui", (), True, terminal=False)
    console.record("ui", logs.LogRecord(logs.LogKind.STDOUT, 0.0, b"UI-OUTPUT\n"))
    assert out.getvalue() == "UI-OUTPUT\n"


def test_closing_the_console_writes_what_an_unfinished_interactive_run_held_back():
    out, err = io.StringIO(), io.StringIO()
    console = Console(out, err)
    console.run_started("ui", "ui", (), True, terminal=True)
    console.text("held\n")
    console.close()
    assert out.getvalue() == "held\n"


def test_the_console_holds_output_back_only_when_the_started_run_has_the_terminal(monkeypatch):
    from types import SimpleNamespace

    from zest.session.events import RunEvents

    started = []

    class Recording:
        def run_started(self, run_id, task, own, named, terminal=False):
            started.append(terminal)

    run = SimpleNamespace(task="t", own=())
    graph = SimpleNamespace(runs={"r": run}, requested={"r"})
    zestfiles = SimpleNamespace(specs={"t": SimpleNamespace(name="ui")})
    events = RunEvents(zestfiles, graph, None, Recording(), None, None, None, {})  # ty: ignore[invalid-argument-type]
    for has_terminal, given in [(True, True), (True, False), (False, True), (False, False)]:
        monkeypatch.setattr(capture, "has_terminal", lambda has=has_terminal: has)
        events.started("r", given)
    assert started == [True, False, False, False]
