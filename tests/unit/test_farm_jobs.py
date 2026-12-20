"""Farm jobs: spec and result files, the job process's checks, template rendering and the executors' threads."""

import os
import shlex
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
from zest.exec import protocol
from zest.exec.executors.base import End
from zest.exec.executors.lazy import LazyExecutor
from zest.exec.executors.python import PythonExecutor
from zest.exec.executors.template import TemplateExecutor, render
from zest.exec.protocol import ResultEnvelope, Status, TaskRef, WorkItem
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
    spec = os.path.join(Layout(project).run_dir("inv"), "job-1.spec")
    assert _job.main([spec]) == _job.CANCELLED
    assert "cancelled" in capsys.readouterr().err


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
    assert end.envelope is None and end.status == 7 and end.detail == "it broke" and end.what == "job"


def test_a_template_with_a_placeholder_the_run_has_no_amount_for_ends_with_a_message(project):
    executor = template_executor(project, "farm {mem_gb} {command}")
    executor.start(item(), {"cpus": 1})
    (end,) = poll_until(executor, 1)
    assert end.envelope is None and "doesn't use `mem_gb`" in end.detail


def test_cancelling_a_template_job_stops_the_submit_command_and_writes_the_cancel_marker(project):
    executor = template_executor(project, "sleep 60")
    handle = executor.start(item(), {"cpus": 1})
    time.sleep(0.2)
    started = time.monotonic()
    executor.cancel(handle)
    assert time.monotonic() - started < 10
    assert os.path.exists(os.path.join(Layout(project).run_dir("inv"), protocol.CANCEL_MARKER))
    assert executor.poll(0.2) == []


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
        return RecordedJob(self)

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
    assert end.envelope is None and end.status == 9 and end.what == "job"


def test_a_cancelled_job_reports_no_end(project):
    farm = Recorded()
    executor = python_executor(project, farm)
    handle = executor.start(item(), {"cpus": 1})
    executor.cancel(handle)
    time.sleep(0.2)
    assert executor.poll(0.1) == []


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
    class Job:
        def wait(self):
            time.sleep(0.3)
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


def test_submit_interactive_runs_an_interactive_item_when_the_object_has_it(project):
    farm = Recorded(with_interactive=True)
    executor = python_executor(project, farm)
    executor.start(item(interactive=True), {"cpus": 1})
    executor.start(item("b"), {"cpus": 1})
    assert [w for w, _ in farm.calls if w.startswith("submit")] == ["submit_interactive", "submit"]
    farm.jobs[0].release.set()


def test_close_is_optional(project):
    python_executor(project, Recorded(with_close=False)).close()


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
