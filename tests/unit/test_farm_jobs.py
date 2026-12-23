"""Farm jobs: spec and result files, the job process's checks, template rendering and the executors' threads."""

import contextlib
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time

import pytest

from zest import _job
from zest._version import __version__
from zest.core import ir
from zest.core.errors import UsageError
from zest.core.resources import Capacity, template_fields
from zest.exec import procs, protocol
from zest.exec.executors.base import End, Process
from zest.exec.executors.lazy import LazyExecutor
from zest.exec.executors.python import PythonExecutor
from zest.exec.executors.template import TemplateExecutor, render
from zest.exec.protocol import ResultEnvelope, Status, TaskRef, WorkItem
from zest.frontend.declarations import ExecutorDecl
from zest.session import workspace as session_workspace
from zest.state.layout import Layout


def item(run="run-1", interactive=False):
    return WorkItem(
        invocation="inv",
        run=run,
        task=TaskRef("/p/Zestfile.py:job", ir.Locator("/p/Zestfile.py", "m", "job"), ()),
        log="/p/log",
        interactive=interactive,
    )


def envelope(run="run-1", status=Status.OK):
    return ResultEnvelope(run=run, status=status)


@pytest.fixture
def project(tmp_path):
    root = str(tmp_path)
    os.makedirs(Layout(root).run_dir("inv"))
    return root


def poll_until(executor, count, timeout=10.0):
    ends: list[End] = []
    deadline = time.monotonic() + timeout
    while len(ends) < count and time.monotonic() < deadline:
        ends.extend(executor.poll(0.05))
    return ends


# spec and result files --------------------------------------------------------------------------------------


def test_a_spec_file_gives_back_its_items(tmp_path):
    path = str(tmp_path / "job-1.spec")
    protocol.write_spec(path, "/p", [item("a"), item("b")])
    assert [i.run for i in protocol.read_spec(path, "/p")] == ["a", "b"]


def test_a_spec_for_another_project_root_is_refused_before_it_is_unpickled(tmp_path):
    path = str(tmp_path / "job-1.spec")
    protocol.write_spec(path, "/p", [item()])
    with pytest.raises(protocol.HeaderError, match="work for /p sent to a worker for /other"):
        protocol.read_spec(path, "/other")


@pytest.mark.parametrize(
    ("number", "version", "message"),
    [
        ("999", __version__, f"protocol 999 / Zest {__version__} sent to protocol {protocol.PROTOCOL}"),
        (str(protocol.PROTOCOL), "0.0.0-other", f"protocol {protocol.PROTOCOL} / Zest 0.0.0-other sent to protocol"),
    ],
    ids=["protocol", "version"],
)
def test_a_spec_from_another_protocol_or_version_is_refused_and_its_body_isnt_read(tmp_path, number, version, message):
    path = tmp_path / "job-1.spec"
    header = b"\t".join([protocol.MARKER, number.encode(), version.encode(), b"/p"]) + b"\n"
    path.write_bytes(header + b"not a pickle")
    with pytest.raises(protocol.HeaderError, match=message):
        protocol.read_spec(str(path), "/p")


def test_a_spec_that_ends_inside_its_frame_is_refused(tmp_path):
    path = tmp_path / "job-1.spec"
    path.write_bytes(protocol.header_line("/p") + protocol.encode_frame(b"xxxx")[:-2])
    with pytest.raises(protocol.HeaderError, match="incomplete"):
        protocol.read_spec(str(path), "/p")


def test_the_result_file_is_next_to_the_spec():
    assert protocol.result_path("/p/.zest/runs/i/job-3.spec") == "/p/.zest/runs/i/job-3.result"


def test_a_result_file_gives_back_its_envelopes(tmp_path):
    path = str(tmp_path / "job-1.result")
    protocol.write_result(path, [envelope("a"), envelope("b", Status.FAILED)])
    assert [(e.run, e.status) for e in protocol.read_result(path) or []] == [("a", Status.OK), ("b", Status.FAILED)]


def test_a_missing_or_incomplete_result_file_is_none(tmp_path):
    assert protocol.read_result(str(tmp_path / "none.result")) is None
    partial = tmp_path / "part.result"
    partial.write_bytes(protocol.encode_frame(b"xxxx")[:-1])
    assert protocol.read_result(str(partial)) is None


# the job process ------------------------------------------------------------------------------------------


def test_the_project_is_found_from_the_run_directory_of_a_spec():
    assert _job._project_of("/p/.zest/runs/inv") == "/p"
    assert _job._project_of("/p/runs/inv") is None
    assert _job._project_of("/p/.zest/other/inv") is None


def test_a_job_started_by_hand_is_refused(capsys):
    assert _job.main([]) == 2
    assert "started by zest" in capsys.readouterr().err


def test_a_spec_outside_a_runs_directory_is_refused(tmp_path, capsys):
    assert _job.main([str(tmp_path / "job-1.spec")]) == 2
    assert "isn't in a project's .zest/runs/" in capsys.readouterr().err


def test_a_job_refuses_a_spec_made_for_another_project_root(project, capsys):
    spec = os.path.join(Layout(project).run_dir("inv"), "job-1.spec")
    protocol.write_spec(spec, "/somewhere/else", [item()])
    assert _job.main([spec]) == 2
    assert "work for /somewhere/else sent to a worker for" in capsys.readouterr().err
    assert not os.path.exists(protocol.result_path(spec))


def test_a_job_refuses_a_spec_of_another_protocol_version(project, capsys):
    spec = os.path.join(Layout(project).run_dir("inv"), "job-1.spec")
    header = b"\t".join([protocol.MARKER, b"999", __version__.encode(), os.fsencode(project)]) + b"\n"
    with open(spec, "wb") as f:
        f.write(header + b"x")
    assert _job.main([spec]) == 2
    assert "protocol 999" in capsys.readouterr().err


def test_a_job_whose_run_directory_is_gone_stops_as_cancelled(project, capsys):
    run_dir = Layout(project).run_dir("inv")
    spec = os.path.join(run_dir, "job-1.spec")
    protocol.write_spec(spec, project, [item()])
    shutil.rmtree(run_dir)
    assert _job.main([spec]) == _job.CANCELLED
    assert "run directory is gone" in capsys.readouterr().err


def test_a_job_whose_spec_file_is_missing_from_an_existing_run_directory_says_so(project, capsys):
    spec = os.path.join(Layout(project).run_dir("inv"), "job-1.spec")
    assert _job.main([spec]) == 2
    assert "the spec file" in capsys.readouterr().err


def test_the_job_process_exits_130_without_a_result_when_the_cancel_marker_exists(project):
    run_dir = Layout(project).run_dir("inv")
    spec = os.path.join(run_dir, "job-1.spec")
    protocol.write_spec(spec, project, [item()])
    open(os.path.join(run_dir, protocol.CANCEL_MARKER), "wb").close()
    done = subprocess.run([sys.executable, "-m", "zest._job", spec], check=False, capture_output=True, text=True)
    assert done.returncode == 130
    assert "was cancelled" in done.stderr
    assert not os.path.exists(protocol.result_path(spec))


class Halted(Exception):
    """Raised by the replacement of `_job._stop` to end the watching thread."""


@pytest.fixture
def watching(monkeypatch):
    """Runs `_job._watch` on a thread, with `_job._stop` replaced by an event, and gives back the event."""
    stopped = threading.Event()

    def stop():
        stopped.set()
        raise Halted  # ends the watching thread, as `os._exit` ends the process

    monkeypatch.setattr(_job, "WATCH_INTERVAL", 0.01)
    monkeypatch.setattr(_job, "_stop", stop)
    return stopped


def watch(run_dir):
    def run():
        with contextlib.suppress(Halted):
            _job._watch(run_dir)

    threading.Thread(target=run, daemon=True).start()


def test_the_watch_stops_the_job_when_the_cancel_marker_appears(project, watching):
    run_dir = Layout(project).run_dir("inv")
    watch(run_dir)
    assert not watching.wait(0.1)
    open(os.path.join(run_dir, protocol.CANCEL_MARKER), "wb").close()
    assert watching.wait(5)


def test_the_watch_stops_the_job_when_the_run_directory_is_gone(project, watching):
    run_dir = Layout(project).run_dir("inv")
    watch(run_dir)
    assert not watching.wait(0.1)
    shutil.rmtree(run_dir)
    assert watching.wait(5)


def test_the_run_is_not_cancelled_while_its_directory_has_no_marker(project):
    assert not _job._cancelled(Layout(project).run_dir("inv"))


def test_the_job_process_exits_2_for_a_spec_it_refuses(project):
    spec = os.path.join(Layout(project).run_dir("inv"), "job-1.spec")
    protocol.write_spec(spec, "/somewhere/else", [item()])
    done = subprocess.run([sys.executable, "-m", "zest._job", spec], check=False, capture_output=True, text=True)
    assert done.returncode == 2
    assert "work for /somewhere/else" in done.stderr


# template rendering ---------------------------------------------------------------------------------------


def test_placeholders_are_the_amounts_of_the_run():
    line = render(
        "farm --cpus {cpus} --mem {mem_gb}G -- {command}",
        ["python", "-m", "zest._job", "/s"],
        {"cpus": 4, "mem_gb": 16},
    )
    assert line == "farm --cpus 4 --mem 16G -- python -m zest._job /s"


def test_the_command_is_quoted_for_the_shell():
    line = render("run {command}", ["python", "/a path/it's.spec"], {"cpus": 1})
    assert line == "run python '/a path/it'\"'\"'s.spec'"


def test_a_doubled_brace_is_a_brace():
    assert render("echo {{x}} {cpus}", [], {"cpus": 1}) == "echo {x} 1"


def test_an_amount_the_run_doesnt_declare_is_an_error_naming_it():
    with pytest.raises(UsageError, match=r"(?s)`\{mem_gb\}`.*doesn't use `mem_gb`.*@uses\(mem_gb=\.\.\.\)"):
        render("farm --mem {mem_gb}G -- {command}", [], {"cpus": 1})


def test_the_fields_of_a_template_are_listed_once_in_order():
    assert template_fields("a {cpus} {command} {cpus} {{b}} {mem_gb:03}") == ("cpus", "command", "mem_gb")


@pytest.mark.parametrize("template", ["{}", "{0}", "{a.b}", "{a[0]}"])
def test_a_placeholder_that_isnt_a_name_is_refused(template):
    with pytest.raises(UsageError, match="isn't the name of a resource"):
        template_fields(template)


@pytest.mark.parametrize("template", ["{cpus", "cpus}"])
def test_unbalanced_braces_are_refused(template):
    with pytest.raises(UsageError, match="isn't valid"):
        template_fields(template)


# the template executor ------------------------------------------------------------------------------------


def template_executor(project, submit, interactive=None):
    return TemplateExecutor("farm", submit, interactive, Capacity({}), Layout(project), "inv", project)


def test_a_template_job_that_writes_a_result_ends_with_it(project, tmp_path):
    # The submit command stands for a job: it writes the result for the spec that is the last word of `{command}`,
    # and exits with the task's status.
    script = tmp_path / "fake_job.py"
    script.write_text(
        "import sys\n"
        "from zest.exec import protocol\n"
        "spec = sys.argv[-1]\n"
        "protocol.write_result(protocol.result_path(spec), [protocol.ResultEnvelope('run-1', protocol.Status.FAILED)])\n"
        "sys.exit(1)\n"
    )
    executor = template_executor(project, f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {{command}}")
    executor.start(item(), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.envelope is not None and end.envelope.status == Status.FAILED


def test_a_template_job_that_leaves_no_result_ends_with_the_exit_status_and_the_output(project):
    executor = template_executor(project, "echo it broke; exit 7")
    executor.start(item(), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.envelope is None and end.status == 7 and end.detail == "it broke" and end.what == Process.JOB


def test_a_template_with_a_placeholder_the_run_has_no_amount_for_ends_with_a_message(project):
    executor = template_executor(project, "farm {mem_gb} {command}")
    executor.start(item(), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.envelope is None and "doesn't use `mem_gb`" in end.detail


def running(pid):
    """Say whether a process is running; a zombie that nothing has collected isn't."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], check=False, capture_output=True, text=True)
    return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")


def wait_for_file(path, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not os.path.exists(path) or os.path.getsize(path) == 0:
        assert time.monotonic() < deadline, f"{path} wasn't written"
        time.sleep(0.01)


def test_cancelling_a_template_job_stops_the_submit_command_and_what_it_started(project, tmp_path):
    pid_file = tmp_path / "pid"
    executor = template_executor(project, f"sleep 60 & echo $! > {pid_file}; wait")
    handle = executor.start(item(), {"cpus": 1})
    wait_for_file(str(pid_file))
    pid = int(pid_file.read_text())
    assert running(pid)
    executor.cancel(handle)
    assert not running(pid)
    assert executor.poll(0.2) == []


def test_cancelling_a_template_job_writes_the_cancel_marker(project):
    executor = template_executor(project, "sleep 60")
    handle = executor.start(item(), {"cpus": 1})
    executor.cancel(handle)
    assert os.path.exists(os.path.join(Layout(project).run_dir("inv"), protocol.CANCEL_MARKER))


def test_the_interactive_template_is_used_for_an_interactive_item(project):
    executor = template_executor(project, "echo batch >&2; exit 3", interactive="exit 4")
    executor.start(item(interactive=True), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.status == 4


def test_an_interactive_item_uses_the_batch_template_when_there_is_no_interactive_one(project):
    executor = template_executor(project, "exit 3")
    executor.start(item(interactive=True), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.status == 3


# the Python executor's threads ------------------------------------------------------------------------------


class Recorded:
    """A user's executor that notes the thread of every call and holds each job's `wait` until it is released."""

    def __init__(self, with_interactive=False, with_close=True):
        self.calls: list[tuple[str, int]] = []
        self.commands: list[list[str]] = []
        self.resources: list[dict[str, int]] = []
        self.jobs: list[RecordedJob] = []
        if with_interactive:
            self.submit_interactive = self._submit_interactive
        if with_close:
            self.close = self._close

    def _note(self, what):
        self.calls.append((what, threading.get_ident()))

    def submit(self, command, resources):
        self._note("submit")
        self.commands.append(command)
        self.resources.append(resources)
        job = RecordedJob(self)
        self.jobs.append(job)
        return job

    def _submit_interactive(self, command, resources):
        self._note("submit_interactive")
        job = RecordedJob(self)
        self.jobs.append(job)
        return job

    def _close(self):
        self._note("close")

    def threads(self, what):
        return [t for w, t in self.calls if w == what]


class RecordedJob:
    def __init__(self, farm, code=0):
        self.farm = farm
        self.code = code
        self.release = threading.Event()
        self.waiting = threading.Event()

    def wait(self):
        self.farm._note("wait")
        self.waiting.set()
        self.release.wait(10)
        return self.code

    def cancel(self):
        self.farm._note("cancel")
        self.release.set()


def python_executor(project, farm):
    return PythonExecutor("py", farm, Capacity({}), Layout(project), "inv", project)


def test_submit_cancel_and_close_are_called_from_one_thread_and_each_wait_from_a_thread_of_its_own(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    first = executor.start(item("a"), {"cpus": 1})
    second = executor.start(item("b"), {"cpus": 1})
    assert all(job.waiting.wait(5) for job in farm.jobs)  # both waits are blocked at the same time
    executor.cancel(first)
    executor.cancel(second)
    executor.close()
    mine = threading.get_ident()
    assert farm.threads("submit") == [mine, mine]
    assert farm.threads("cancel") == [mine, mine]
    assert farm.threads("close") == [mine]
    waits = farm.threads("wait")
    assert len(waits) == 2 and len(set(waits)) == 2 and mine not in waits


def test_submit_receives_the_job_command_and_the_amounts_of_the_item(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    executor.start(item(), {"cpus": 4, "mem_gb": 16})
    (command,) = farm.commands
    assert command[0] == sys.executable and command[1:3] == ["-m", "zest._job"] and command[3].endswith(".spec")
    assert farm.resources == [{"cpus": 4, "mem_gb": 16}]
    assert protocol.read_spec(command[3], project)[0].run == "run-1"
    farm.jobs[0].release.set()


def test_an_end_carries_the_result_the_job_wrote(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    executor.start(item(), {"cpus": 1})
    spec = farm.commands[0][3]
    protocol.write_result(protocol.result_path(spec), [envelope(status=Status.FAILED)])
    farm.jobs[0].code = 1
    farm.jobs[0].release.set()
    (end,) = poll_until(executor, 1)
    assert end.envelope is not None and end.envelope.status == Status.FAILED


def test_an_end_without_a_result_carries_the_exit_code_of_wait(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    executor.start(item(), {"cpus": 1})
    farm.jobs[0].code = 9
    farm.jobs[0].release.set()
    (end,) = poll_until(executor, 1)
    assert end.envelope is None and end.status == 9 and end.what == Process.JOB


def test_a_cancelled_job_reports_no_end_even_after_its_wait_returns(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    handle = executor.start(item(), {"cpus": 1})
    assert farm.jobs[0].waiting.wait(5)
    executor.cancel(handle)  # the job's `cancel` releases its `wait`, which then reports the end
    started = time.monotonic()
    assert executor.poll(5) == []
    assert time.monotonic() - started < 4  # poll returned because the end arrived, and dropped it


def test_a_submit_that_raises_ends_the_job_with_the_message(project):
    class Broken:
        def submit(self, command, resources):
            raise RuntimeError("no queue")

    executor = python_executor(project, Broken())
    executor.start(item(), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.envelope is None and "RuntimeError: no queue" in end.detail


def test_a_wait_that_raises_ends_the_job_with_the_message(project):
    class Job:
        def wait(self):
            raise OSError("lost")

        def cancel(self):
            pass

    class Farm:
        def submit(self, command, resources):
            return Job()

    executor = python_executor(project, Farm())
    executor.start(item(), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.envelope is None and "OSError: lost" in end.detail


def test_a_cancel_that_raises_is_reported_and_doesnt_stop_the_caller(project, capsys):
    released = threading.Event()

    class Job:
        def wait(self):
            released.wait(10)
            return 0

        def cancel(self):
            raise RuntimeError("can't")

    class Farm:
        def submit(self, command, resources):
            return Job()

    executor = python_executor(project, Farm())
    handle = executor.start(item(), {"cpus": 1})
    executor.cancel(handle)
    assert "`cancel` of a job of `py` raised RuntimeError: can't" in capsys.readouterr().err
    released.set()


def test_submit_interactive_runs_an_interactive_item_when_the_object_has_it(project):
    farm = Recorded(with_interactive=True)
    executor = python_executor(project, farm)
    executor.start(item(interactive=True), {"cpus": 1})
    executor.start(item("b"), {"cpus": 1})
    assert [w for w, _ in farm.calls if w.startswith("submit")] == ["submit_interactive", "submit"]
    assert farm.threads("submit_interactive") == [threading.get_ident()]
    for job in farm.jobs:
        job.release.set()


def test_close_is_optional(project):
    python_executor(project, Recorded(with_close=False)).close()


def test_a_close_that_raises_is_reported_as_a_warning_and_doesnt_stop_the_caller(project, capsys):
    class Farm:
        def submit(self, command, resources): ...

        def close(self):
            raise RuntimeError("still busy")

    python_executor(project, Farm()).close()
    assert "warning: `close` of `py` raised RuntimeError: still busy" in capsys.readouterr().err


def test_a_job_that_ended_is_forgotten_by_the_executor(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    executor.start(item(), {"cpus": 1})
    assert executor._jobs
    farm.jobs[0].release.set()
    poll_until(executor, 1)
    assert executor._jobs == {}


# what is left of the invocation's jobs ------------------------------------------------------------------------


def test_an_executor_is_settled_when_every_job_ended_and_none_was_cancelled(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    assert executor.settled
    executor.start(item(), {"cpus": 1})
    assert not executor.settled
    farm.jobs[0].release.set()
    poll_until(executor, 1)
    assert executor.settled


def test_an_executor_that_cancelled_a_job_isnt_settled_though_the_job_ended(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    handle = executor.start(item(), {"cpus": 1})
    executor.cancel(handle)
    executor.poll(1)
    assert not executor.settled


def test_a_lazy_executor_that_wasnt_made_is_settled(project):
    lazy = LazyExecutor("py", Capacity({}), lambda: python_executor(project, Recorded()))
    assert lazy.settled


@pytest.fixture
def workspaces(monkeypatch):
    """Replaces the local executor of a workspace, which the farm executors only need for its interpreter."""

    class Local:
        python = sys.executable
        settled = True

        def __init__(self, *args):
            pass

        def prestart(self):
            pass

        def close(self, stop=False):
            pass

    monkeypatch.setattr(session_workspace, "LocalExecutor", Local)
    monkeypatch.setattr(procs, "subreap", lambda: False)
    monkeypatch.setattr(procs, "stop_orphans", lambda *a, **k: None)


def farm_decl(submit):
    return ExecutorDecl("farm", submit, None, None, None, ())


def test_the_run_directory_is_removed_when_every_farm_job_ended(tmp_path, workspaces):
    with session_workspace.Workspace(str(tmp_path), Capacity({"cpus": 1})) as workspace:
        (farm,) = workspace.farms({"farm": farm_decl("exit 0 # {command}")})
        farm.start(item(), {"cpus": 1})
        assert poll_until(farm, 1)
        run_dir = workspace.layout.run_dir(workspace.id)
        assert os.path.isdir(run_dir)
    assert not os.path.exists(run_dir)


def test_the_run_directory_stays_with_its_cancel_marker_when_a_farm_job_was_cancelled(tmp_path, workspaces):
    with session_workspace.Workspace(str(tmp_path), Capacity({"cpus": 1})) as workspace:
        (farm,) = workspace.farms({"farm": farm_decl("sleep 60 # {command}")})
        farm.cancel(farm.start(item(), {"cpus": 1}))
        run_dir = workspace.layout.run_dir(workspace.id)
    assert os.path.exists(os.path.join(run_dir, protocol.CANCEL_MARKER))


def test_the_run_directory_stays_when_a_farm_job_may_still_be_running(tmp_path, workspaces):
    with session_workspace.Workspace(str(tmp_path), Capacity({"cpus": 1})) as workspace:
        (farm,) = workspace.farms({"farm": farm_decl("sleep 60 # {command}")})
        handle = farm.start(item(), {"cpus": 1})
        run_dir = workspace.layout.run_dir(workspace.id)
    assert os.path.isdir(run_dir)
    farm.cancel(handle)  # ends the submit command that the test left running


# the lazy executor ------------------------------------------------------------------------------------------


def test_a_lazy_executor_is_made_by_its_first_start_and_closed_only_when_made(project):
    farm = Recorded()
    made = []

    def make():
        made.append(1)
        return python_executor(project, farm)

    lazy = LazyExecutor("py", Capacity({}), make)
    assert lazy.poll(0) == []
    lazy.close()
    assert made == [] and farm.threads("close") == []
    lazy.start(item(), {"cpus": 1})
    lazy.start(item("b"), {"cpus": 1})
    assert made == [1]
    lazy.close()
    assert len(farm.threads("close")) == 1
    for job in farm.jobs:
        job.release.set()


@pytest.fixture
def stop_calls(monkeypatch):
    """Record what a stop does and in what order, without stopping the test process."""
    calls = []
    monkeypatch.setattr(_job, "_stopping", threading.Event())
    monkeypatch.setattr(procs, "refuse_commands", lambda: calls.append("refuse"))
    monkeypatch.setattr(procs, "halt", lambda *a, **k: calls.append("halt"))
    monkeypatch.setattr(procs, "interrupt", lambda ident: calls.append("interrupt"))
    monkeypatch.setattr(_job.claims, "abandon", lambda: calls.append("abandon"))
    return calls


def test_a_stop_on_the_main_thread_stops_the_task_and_leaves_ending_the_item_to_the_runtime(stop_calls):
    with pytest.raises(procs.Halted):
        _job._stop()
    assert stop_calls == ["refuse", "halt"]  # the claims aren't given back here: the task is still on this thread


def test_a_stop_from_the_watching_thread_interrupts_the_main_thread_and_stops_commands_before_giving_claims_back(
    stop_calls, monkeypatch
):
    monkeypatch.setattr(_job, "STOP_GRACE", 0.01)
    ended = []

    class Exit(BaseException):
        pass

    def fake_exit(code):
        ended.append(code)
        raise Exit

    monkeypatch.setattr(_job.os, "_exit", fake_exit)

    def watcher():
        with contextlib.suppress(Exit):
            _job._stop()

    thread = threading.Thread(target=watcher)
    thread.start()
    thread.join(5)
    assert stop_calls == ["refuse", "interrupt", "halt", "abandon"]
    assert ended == [_job.CANCELLED]
