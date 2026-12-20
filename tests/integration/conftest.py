"""Shared harness for the integration tests.

These tests check Zest's user surface as described in docs/Zestfiles.md. They
drive the real `zest` command in a fresh project directory and look only at
what a user could see: exit codes, terminal output, files on disk, and events
that task bodies and stand-in tools record.

Harness assumptions (listed on the wiki Details page):
- Zestfiles import Zest's names explicitly, e.g. `from zest import needs, sh, Out`.
- Zest keeps its cache in `.zest/` at the project root (see docs/Zestfiles.md),
  so every test's fresh project starts with an empty cache. HOME and
  XDG_CACHE_HOME still point into the test's temporary directory, so nothing
  can leak between tests through the user's own directories.
- `zest` exits with 0 on success and non-zero on any failure or usage error.
"""

import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

SUPPORT = Path(__file__).parent / "support"


def zest_command() -> list[str]:
    """The command that runs Zest: the `zest` script installed next to this Python."""
    script = Path(sys.executable).with_name("zest")
    if script.exists():
        return [str(script)]
    found = shutil.which("zest")
    if found:
        return [found]
    raise RuntimeError("can't find the `zest` command; run the tests with `uv run pytest`")


@dataclass
class Result:
    """What one `zest` invocation did."""

    code: int
    out: str
    err: str

    @property
    def output(self) -> str:
        """stdout followed by stderr, for checks that don't care which stream was used."""
        return self.out + self.err

    @property
    def ok(self) -> bool:
        return self.code == 0

    def __repr__(self) -> str:
        return f"<zest exited {self.code}>\n--- stdout ---\n{self.out}\n--- stderr ---\n{self.err}"


class Running:
    """A `zest` started in the background, for tests that interrupt it or interact with it."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc

    def interrupt(self) -> None:
        """Send Ctrl-C (SIGINT) to Zest."""
        self.proc.send_signal(signal.SIGINT)

    def wait(self, timeout: float = 120) -> Result:
        out, err = self.proc.communicate(timeout=timeout)
        return Result(self.proc.returncode, out, err)


class Project:
    """A temporary project directory, with helpers to write Zestfiles and run `zest` in it."""

    def __init__(self, root: Path, events: Path, env: dict[str, str]):
        self.root = root
        self.events_file = events
        self.env = env

    # Files -----------------------------------------------------------------

    def path(self, relpath: str | os.PathLike = ".") -> Path:
        return self.root / relpath

    def write(self, relpath: str | os.PathLike, text: str = "") -> Path:
        """Write a file (dedented), creating parent directories. Returns its absolute path."""
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
        return path

    def zestfile(self, source: str, dir: str | os.PathLike = ".") -> Path:
        """Write `<dir>/Zestfile.py` (dedented)."""
        return self.write(Path(dir) / "Zestfile.py", source)

    def read(self, relpath: str | os.PathLike) -> str:
        return (self.root / relpath).read_text()

    # Running zest ----------------------------------------------------------

    def _cwd(self, cwd) -> Path:
        return self.root if cwd is None else (self.root / cwd)

    def _env(self, env) -> dict[str, str]:
        return {**self.env, **(env or {})}

    def zest(self, *args: str, cwd=None, input: str | None = None, env=None, timeout: float = 120) -> Result:
        """Run `zest ARGS...` with pipes (not a terminal) and wait for it."""
        proc = subprocess.run(
            [*zest_command(), *args],
            cwd=self._cwd(cwd),
            env=self._env(env),
            input=input,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return Result(proc.returncode, proc.stdout, proc.stderr)

    def zest_tty(
        self, *args: str, cwd=None, input: str | None = None, env=None, timeout: float = 120, during=None
    ) -> Result:
        """Run `zest ARGS...` attached to a pseudo-terminal, as if a person ran it.

        `input` is typed into the terminal once Zest has started. stdout and
        stderr share the terminal, so everything is in `Result.out`.

        `during(master, proc)` is called once Zest has started, before its output is read. It can look at the
        terminal through `master` (`termios.tcgetattr(master)`) and signal or wait for `proc`.
        """
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [*zest_command(), *args],
            cwd=self._cwd(cwd),
            env=self._env(env),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave)
        if input:
            os.write(master, input.encode())
        chunks: list[bytes] = []
        deadline = time.monotonic() + timeout
        try:
            if during is not None:
                during(master, proc)
            while True:
                if time.monotonic() > deadline:
                    proc.kill()
                    raise TimeoutError(f"zest {' '.join(args)} didn't finish within {timeout}s")
                ready, _, _ = select.select([master], [], [], 0.05)
                if ready:
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        data = b""
                    if not data:
                        break
                    chunks.append(data)
                elif proc.poll() is not None:
                    break
        finally:
            proc.wait()
            os.close(master)
        text = b"".join(chunks).decode(errors="replace").replace("\r\n", "\n")
        return Result(proc.returncode, text, "")

    def start(self, *args: str, cwd=None, env=None) -> Running:
        """Start `zest ARGS...` in the background, with pipes."""
        proc = subprocess.Popen(
            [*zest_command(), *args],
            cwd=self._cwd(cwd),
            env=self._env(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return Running(proc)

    def out_dir(self, *args: str, cwd=None) -> Path:
        """A task's output directory, from `zest ARGS... --where`."""
        result = self.zest(*args, "--where", cwd=cwd)
        assert result.ok, result
        return Path(result.out.strip())

    # Events recorded by task bodies and stand-in tools ---------------------

    def events(self, name: str | None = None) -> list[dict]:
        if not self.events_file.exists():
            return []
        events = [json.loads(line) for line in self.events_file.read_text().splitlines() if line]
        return events if name is None else [e for e in events if e["event"] == name]

    def count(self, name: str) -> int:
        """How many times an event called `name` was recorded, e.g. how many times a task body ran."""
        return len(self.events(name))

    def clear_events(self) -> None:
        self.events_file.unlink(missing_ok=True)

    def wait_for_event(self, name: str, timeout: float = 30) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self.events(name)
            if found:
                return found[0]
            time.sleep(0.02)
        raise TimeoutError(f"no {name!r} event within {timeout}s")


@pytest.fixture(scope="session", autouse=True)
def _zest_importable() -> None:
    """Stop at once, with an explanation, if the installed `zest` can't be imported."""
    proc = subprocess.run([sys.executable, "-c", "import zest"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        pytest.exit(
            "`import zest` fails in the test environment, so every test would fail for the wrong reason.\n"
            "On macOS with Python 3.14, a .pth file in the venv may have been marked hidden, which Python "
            "skips. Fix it with:\n  chflags nohidden .venv/lib/python3.*/site-packages/*.pth\n\n" + proc.stderr,
            returncode=1,
        )


@pytest.fixture(scope="session")
def tool_bin(tmp_path_factory) -> Path:
    """A directory of stand-in tools (`fake-tool`, `fake-farm`) to put on PATH."""
    bin_dir = tmp_path_factory.mktemp("bin")
    for name, script in {"fake-tool": "fake_tool.py", "fake-farm": "fake_farm.py"}.items():
        wrapper = bin_dir / name
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{SUPPORT / script}" "$@"\n')
        wrapper.chmod(0o755)
    return bin_dir


@pytest.fixture(autouse=True)
def zest_env(tmp_path, monkeypatch, tool_bin) -> dict[str, str]:
    """Isolate every test: its own cache, home directory and event log, and the stand-in tools on PATH.

    The variables are set in os.environ too, so `pytester` runs inherit them.
    """
    home = tmp_path / "home"
    home.mkdir()
    settings = {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "ZEST_TEST_EVENTS": str(tmp_path / "events.jsonl"),
        "ZEST_TEST_BARRIERS": str(tmp_path / "barriers"),
        "PATH": f"{tool_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "PYTHONPATH": os.pathsep.join(filter(None, [str(SUPPORT), os.environ.get("PYTHONPATH")])),
        "NO_COLOR": "1",
        "COLUMNS": "200",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    return dict(os.environ)


@pytest.fixture
def project(tmp_path, zest_env) -> Project:
    """An empty project directory to write a Zestfile into."""
    root = tmp_path / "project"
    root.mkdir()
    return Project(root, Path(zest_env["ZEST_TEST_EVENTS"]), zest_env)
