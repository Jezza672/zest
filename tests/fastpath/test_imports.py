"""J45: the fast-path commands must not import heavy modules.

Runs the installed `zest` with PYTHONPROFILEIMPORTTIME=1 and reads the imported modules from stderr.
Each command runs twice and the second run is checked, so cached bytecode is in place.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

FORBIDDEN = {
    "pickle",
    "_pickle",
    "subprocess",
    "threading",
    "pytest",
    "_pytest",
    "inspect",
    "dataclasses",
    "concurrent.futures",
    "multiprocessing",
}
FORBIDDEN_PREFIXES = ("zest.exec.", "zest.state.")
COMMANDS = [
    [],
    ["--list", "--all"],
    ["synth", "--help"],
    ["synth", "--where"],
    ["__complete", "synth", "w"],
    ["__complete", ""],
]


def zest_command() -> list[str]:
    return [str(Path(sys.executable).with_name("zest"))]


def imported_modules(args: list[str], cwd: Path) -> set[str]:
    env = {**os.environ, "PYTHONPROFILEIMPORTTIME": "1"}
    cmd = zest_command() + args
    subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)  # warm the bytecode
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    # lines look like: "import time:       123 |        456 |   zest.surfaces.cli"
    return {m.group(1) for m in re.finditer(r"\|\s+(\S+)\s*$", proc.stderr, re.MULTILINE)}


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("project")
    (root / "Zestfile.py").write_text(
        "from zest import __version__, mark, test\n\n@mark.nightly\n@test\ndef marked_check():\n    pass\n"
    )
    return root


@pytest.mark.parametrize("args", COMMANDS, ids=lambda a: " ".join(a) or "(no arguments)")
def test_fast_path_imports(args, project):
    modules = imported_modules(args, project)
    assert "zest" in modules, "the profile output should list zest itself"
    bad = {m for m in modules if m in FORBIDDEN or m.startswith(FORBIDDEN_PREFIXES)}
    assert not bad, f"fast path imported {sorted(bad)}"


@pytest.mark.parametrize("args", COMMANDS, ids=lambda a: " ".join(a) or "(no arguments)")
def test_fast_path_creates_no_state(args, project):
    imported_modules(args, project)
    runs = project / ".zest" / "runs"
    assert not runs.exists()


# `--version`, a bare `--help` and flag completion read no Zestfile, so they load none of the session or
# the Zestfile frontend (J43).
NO_ZESTFILE_COMMANDS = [["--version"], ["--help"], ["__complete", "--"], ["__complete", "-"], ["--completions", "bash"]]
SESSION_AND_FRONTEND = (
    "zest.session",
    "zest.frontend.loader",
    "zest.frontend.values",
    "zest.frontend.callbacks",
    "zest.frontend.importhook",
    "zest.frontend.transform",
    "zest.frontend.lower",
)


@pytest.mark.parametrize("args", NO_ZESTFILE_COMMANDS, ids=lambda a: " ".join(a))
def test_commands_that_read_no_zestfile_skip_the_session_and_frontend(args, project):
    modules = imported_modules(args, project)
    bad = {m for m in modules if m.startswith(SESSION_AND_FRONTEND)}
    assert not bad, f"imported {sorted(bad)}"


# `--what` and `--log` read manifests, history and logs, so they import the state layer. They start no worker and
# run no task, so the executor and `pickle` stay out. `subprocess` and `threading` come in through `zest.platform`,
# which the state layer's atomic writes use, so they aren't checked here.
STATE_READING_FORBIDDEN = FORBIDDEN - {"dataclasses", "inspect", "subprocess", "threading"}
STATE_READING_PREFIXES = ("zest.exec.",)


@pytest.fixture(scope="module")
def built_project(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("built")
    (root / "pyproject.toml").write_text("")
    (root / "Zestfile.py").write_text(
        "from zest import Out\n\ndef gen(*, out: Out):\n    print('gen-log-line')\n    (out / 'g.txt').write_text('g')\n"
    )
    env = {**os.environ, "NO_COLOR": "1"}
    done = subprocess.run(zest_command() + ["gen"], cwd=root, env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return root


def _imports_of_state_reader(args: list[str], root: Path) -> set[str]:
    modules = imported_modules(args, root)
    assert "zest.state.layout" in modules, "the command should read `.zest/`"
    return modules


def test_what_reads_state_and_runs_nothing(built_project):
    location = next((built_project / "zest-out" / "gen").iterdir())
    args = ["--what", str(location / "g.txt")]
    modules = _imports_of_state_reader(args, built_project)
    bad = {m for m in modules if m in STATE_READING_FORBIDDEN or m.startswith(STATE_READING_PREFIXES)}
    assert not bad, f"imported {sorted(bad)}"


def test_log_reads_state_and_runs_nothing(built_project):
    modules = _imports_of_state_reader(["gen", "--log"], built_project)
    bad = {m for m in modules if m in STATE_READING_FORBIDDEN or m.startswith(STATE_READING_PREFIXES)}
    assert not bad, f"imported {sorted(bad)}"
