"""Ctrl-C while local tasks run: exit status 130 and no process of the run left."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="finds processes through /proc")

ZESTFILE = """
import os
import subprocess
import time
from pathlib import Path
from zest import each

def work(i: int = each(range(3))):
    # a child that detaches from the task, which the run still has to stop
    subprocess.Popen(["sleep", os.environ["ZEST_TEST_MARKER"]], start_new_session=True)
    Path(f"started-{i}").write_text("x")
    time.sleep(300)
"""


def processes_with(marker: str) -> list[int]:
    """The ids of the processes whose command line has `marker` as an argument."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            words = entry.joinpath("cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if marker.encode() in words:
            found.append(int(entry.name))
    return found


def test_ctrl_c_exits_130_and_leaves_no_process_of_the_run_alive(tmp_path):
    marker = f"{300 + os.getpid() % 1000}.{os.getpid()}"
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "Zestfile.py").write_text(ZESTFILE)
    command = [str(Path(sys.executable).with_name("zest")), "work", "-j", "3"]
    left: list[int] = []
    proc = subprocess.Popen(
        command,
        cwd=tmp_path,
        env={**os.environ, "ZEST_TEST_MARKER": marker},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 60
        while len(list(tmp_path.glob("started-*"))) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(list(tmp_path.glob("started-*"))) == 3, "the three tasks run together within three CPUs"
        assert processes_with(marker), "the tasks' children are running"
        proc.send_signal(signal.SIGINT)
        proc.communicate(timeout=60)
        left = processes_with(marker)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        for pid in processes_with(marker):
            os.kill(pid, signal.SIGKILL)
    assert proc.returncode == 130
    assert left == []
