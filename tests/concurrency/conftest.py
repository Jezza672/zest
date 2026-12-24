"""Harness for the concurrency tests: several real `zest` processes working in one project at once.

The tests run `zest` as the integration tests do, but keep the processes in the background, kill them and read
`.zest/` while they run. They are Linux only. A test that has to cross the heartbeat timeout sets the test switch
`ZEST_TEST_CLAIM_TIMEOUT` (see `zest.state.live`) to a few seconds.
"""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from zest.platform import adapter

SUPPORT = Path(__file__).parent.parent / "integration" / "support"
CONCURRENCY_SUPPORT = Path(__file__).parent / "support"

# The helper modules in `support/` are imported by name, by the tests and by the processes they spawn.
sys.path.insert(0, str(CONCURRENCY_SUPPORT))


def zest_command() -> list[str]:
    """The command that runs Zest: the `zest` script installed next to this Python."""
    script = Path(sys.executable).with_name("zest")
    if script.exists():
        return [str(script)]
    found = shutil.which("zest")
    if found:
        return [found]
    raise RuntimeError("can't find the `zest` command; run the tests with `uv run pytest`")


class Zest:
    """A `zest` that runs in the background."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc

    def kill(self) -> None:
        """Kill the invocation and every process below it with SIGKILL, as a crash or a power cut would.

        The invocation is stopped first. Otherwise it could notice that its worker is gone and give the worker's
        claims back before it is killed itself, and the claims a test wants to find would be gone.
        """
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.proc.pid, signal.SIGSTOP)
        for pid in [*adapter.descendants(self.proc.pid), self.proc.pid]:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def interrupt(self) -> None:
        """Send Ctrl-C to the invocation's process group, as the terminal does."""
        os.killpg(self.proc.pid, signal.SIGINT)

    def stop(self) -> None:
        """Stop the invocation and every process below it with SIGSTOP, as Ctrl-Z does."""
        for pid in [self.proc.pid, *adapter.descendants(self.proc.pid)]:
            os.kill(pid, signal.SIGSTOP)

    def resume(self) -> None:
        """Continue what `stop` stopped."""
        for pid in [self.proc.pid, *adapter.descendants(self.proc.pid)]:
            os.kill(pid, signal.SIGCONT)

    def wait(self, timeout: float = 120) -> tuple[int, str, str]:
        """Wait for the invocation to end.

        Returns:
            The exit code, the standard output and the standard error.
        """
        out, err = self.proc.communicate(timeout=timeout)
        return self.proc.returncode, out, err


class Project:
    """A project directory with Zestfiles, and the `zest` processes that work in it."""

    def __init__(self, root: Path, env: dict[str, str]):
        self.root = root
        self.env = env
        self.running: list[Zest] = []

    @property
    def claims(self) -> Path:
        return self.root / ".zest" / "claims"

    def zestfile(self, source: str) -> None:
        (self.root / "Zestfile.py").write_text(textwrap.dedent(source))

    def start(self, *args: str, env: dict[str, str] | None = None) -> Zest:
        """Start `zest ARGS...` in the background, in a session of its own."""
        proc = subprocess.Popen(
            [*zest_command(), *args],
            cwd=self.root,
            env={**self.env, **(env or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        started = Zest(proc)
        self.running.append(started)
        return started

    def run(self, *args: str, env: dict[str, str] | None = None, timeout: float = 120) -> tuple[int, str, str]:
        """Run `zest ARGS...` to its end."""
        return self.start(*args, env=env).wait(timeout)

    def events(self, name: str) -> list[dict]:
        path = Path(self.env["ZEST_TEST_EVENTS"])
        if not path.exists():
            return []
        found = [json.loads(line) for line in path.read_text().splitlines() if line]
        return [e for e in found if e["event"] == name]

    def wait_for_event(self, name: str, count: int = 1, timeout: float = 60) -> list[dict]:
        """Wait until a task body has recorded `count` events called `name`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self.events(name)
            if len(found) >= count:
                return found
            time.sleep(0.02)
        raise TimeoutError(f"fewer than {count} {name!r} events within {timeout}s")

    def release(self, name: str) -> None:
        """Let the task bodies that wait for `name` (`claims_testing.wait_for_release`) go on."""
        root = Path(self.env["ZEST_TEST_BARRIERS"]) / name
        root.mkdir(parents=True, exist_ok=True)
        (root / "release").touch()

    def wait_for(self, condition, what: str, timeout: float = 60) -> None:
        """Wait until `condition()` is true."""
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what} didn't happen within {timeout}s")
            time.sleep(0.02)

    def claim_records(self) -> list[dict]:
        """The content of every claim file."""
        found = []
        for path in sorted(self.claims.glob("c-*")) if self.claims.exists() else []:
            try:
                found.append(json.loads(path.read_text()))
            except ValueError:
                continue
        return found


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "ZEST_TEST_EVENTS": str(tmp_path / "events.jsonl"),
        "ZEST_TEST_BARRIERS": str(tmp_path / "barriers"),
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(SUPPORT), str(CONCURRENCY_SUPPORT), os.environ.get("PYTHONPATH")])
        ),
        "NO_COLOR": "1",
        "COLUMNS": "200",
    }
    env.pop("ZEST_TEST_CLAIM_TIMEOUT", None)
    root = tmp_path / "project"
    root.mkdir()
    found = Project(root, env)
    yield found
    for each in found.running:
        if each.proc.poll() is None:
            each.kill()
        each.proc.communicate()


@pytest.fixture
def faulty(monkeypatch):
    """A `FaultyFs` that the state code publishes through, with every fault off."""
    import faulty_fs

    from zest.state import atomic

    found = faulty_fs.FaultyFs()
    monkeypatch.setattr(atomic, "fs", found)
    return found


@pytest.fixture
def faulty_stat(faulty, monkeypatch):
    """The `faulty` filesystem, whose `stat` and `lstat` also replace `os.stat` and `os.lstat`.

    Code that reads attributes with `os.stat` instead of going through `zest.state.atomic.fs` sees the stale
    attributes this way.
    """
    monkeypatch.setattr(os, "stat", faulty.stat)
    monkeypatch.setattr(os, "lstat", faulty.lstat)
    return faulty
