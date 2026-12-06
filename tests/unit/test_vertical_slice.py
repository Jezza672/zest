"""M1's "done when", against the real command: a task runs outside the invoker, its output appears while it
runs, a failure exits 1, and an unknown task exits 2."""

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ZEST = str(Path(sys.executable).with_name("zest"))


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    return tmp_path


def zest(cwd, *args, **kw):
    return subprocess.run([ZEST, *args], cwd=cwd, capture_output=True, text=True, timeout=60, check=False, **kw)


def zestfile(project, text):
    (project / "Zestfile.py").write_text(textwrap.dedent(text))


def test_a_task_runs_outside_the_invoker(project):
    zestfile(
        project,
        """
        import os
        def where():
            print(os.getpid())
    """,
    )
    r = zest(project, "where")
    assert r.returncode == 0
    assert int(r.stdout) not in (os.getpid(),)


def test_task_runs_with_the_zestfile_directory_as_its_working_directory(project):
    (project / "sub").mkdir()
    (project / "sub" / "Zestfile.py").write_text("import os\ndef t():\n    print(os.getcwd())\n")
    r = zest(project, "sub:t")
    assert r.returncode == 0 and os.path.realpath(r.stdout.strip()) == os.path.realpath(project / "sub")


def test_output_appears_while_the_task_runs(project):
    zestfile(
        project,
        """
        import time
        def slow():
            print("early", flush=True)
            time.sleep(2)
    """,
    )
    proc = subprocess.Popen([ZEST, "slow"], cwd=project, stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    started = time.monotonic()
    assert proc.stdout.readline() == "early\n"
    assert time.monotonic() - started < 1.5
    proc.wait(timeout=30)
    assert proc.returncode == 0


def test_failures_and_their_messages(project):
    zestfile(
        project,
        """
        from zest import TaskFailed
        def boom():
            raise ValueError("kaboom")
        def polite():
            raise TaskFailed("not good enough")
    """,
    )
    r = zest(project, "boom")
    assert r.returncode == 1 and "Traceback" in r.stderr and "kaboom" in r.stderr
    r = zest(project, "polite")
    assert r.returncode == 1 and "not good enough" in r.stderr and "Traceback" not in r.stderr
    assert "zest polite" in r.stderr  # the rerun command


def test_unknown_task_exits_2_with_a_suggestion(project):
    zestfile(project, "def build():\n    pass\n")
    r = zest(project, "buid")
    assert r.returncode == 2 and "build" in r.stderr


def test_the_list_shows_public_tasks_and_hides_the_rest(project):
    zestfile(
        project,
        '''
        from zest import hidden
        def shown():
            """Shown."""
        @hidden
        def secret():
            pass
        def _helper():
            pass
    ''',
    )
    r = zest(project)
    assert "shown" in r.stdout and "Shown." in r.stdout and "secret" not in r.stdout
    assert "secret" in zest(project, "--list", "--all").stdout
    assert "_helper" not in zest(project, "--list", "--all").stdout


def test_an_unpicklable_return_value_fails_the_task(project):
    zestfile(
        project,
        """
        def t():
            return lambda: 1
    """,
    )
    r = zest(project, "t")
    assert r.returncode == 1 and "pickl" in r.stderr and "`t`" in r.stderr


def test_a_dying_worker_is_a_failure_not_a_hang(project):
    zestfile(
        project,
        """
        import os
        def die():
            os._exit(3)
    """,
    )
    r = zest(project, "die")
    assert r.returncode == 1 and "worker" in r.stderr


def test_ctrl_c_stops_the_worker_and_exits_130(project):
    zestfile(
        project,
        """
        import time
        def hang():
            print("up", flush=True)
            time.sleep(60)
    """,
    )
    proc = subprocess.Popen([ZEST, "hang"], cwd=project, stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    assert proc.stdout.readline() == "up\n"
    proc.send_signal(signal.SIGINT)
    proc.wait(timeout=20)
    assert proc.returncode == 130
    time.sleep(0.3)
    assert not (project / ".zest" / "runs").exists() or not os.listdir(project / ".zest" / "runs")


def test_a_task_that_starts_a_background_process_does_not_hold_zests_pipes(project):
    zestfile(
        project,
        """
        import subprocess
        def t():
            subprocess.Popen(["sleep", "5"])
    """,
    )
    started = time.monotonic()
    r = zest(project, "t")
    assert r.returncode == 0 and time.monotonic() - started < 4


def test_no_zestfile_is_a_usage_error(tmp_path):
    r = zest(tmp_path)
    assert r.returncode == 2 and "Zestfile" in r.stderr
