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
    "ast",
    "threading",
    "pytest",
    "_pytest",
    "inspect",
    "dataclasses",
    "annotationlib",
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
    (root / "Zestfile.py").write_text("from zest import __version__\n")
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
