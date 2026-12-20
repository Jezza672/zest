"""`--plan` and the run that follows it agree, for every state the cache and the files can be in.

Each case brings a small project into a state, plans, runs, and compares. A task that the plan says would run
has to run, and one the plan says would be restored has to stay untouched. A task the plan can't decide yet, because
it waits for a run, may do either.
"""

import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ZESTFILE = """
    import os
    from pathlib import Path
    from zest import Out, always, creates, each, needs, source

    def trace(name):
        with open(os.environ["TRACE"], "a") as f:
            f.write(name + "\\n")

    @source
    def seeds():
        return [1, 2]

    def a(src: Path = Path("in.txt"), width: int = 8, *, out: Out) -> Path:
        trace("a")  # MARK
        if Path("fail.flag").exists():
            raise SystemExit("a fails")
        (out / "a.txt").write_text(f"{width} {src.read_text()}")
        return out / "a.txt"

    def b(x=needs(a), *, out: Out):
        trace("b")
        (out / "b.txt").write_text(x.read_text())

    def sim(seed: int = each(seeds), *, out: Out):
        trace("sim")
        (out / "s.txt").write_text(str(seed))

    @creates("gen/fixed.txt")
    def fixed():
        trace("fixed")
        Path("gen").mkdir(exist_ok=True)
        Path("gen/fixed.txt").write_text("fixed")

    @always
    def stamp():
        trace("stamp")

    def top(b_result=needs(b), s=needs(sim), f=needs(fixed), st=needs(stamp)):
        trace("top")
"""

ROW = re.compile(r"^\s+(\w+)(?: \u00d7 [\d?]+)?\s+(evaluate|restored|run|unknown|skip|complete|stop)\b", re.MULTILINE)


class Project:
    """A project directory that `zest` runs in, and the tasks it traced."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.trace = root / "trace.log"
        home = root.parent / "home"
        home.mkdir(exist_ok=True)
        self.env = {
            **os.environ,
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "TRACE": str(self.trace),
            "NO_COLOR": "1",
            "COLUMNS": "200",
        }
        (root / "pyproject.toml").write_text("")
        self.write("in.txt", "one")
        self.zestfile(ZESTFILE)

    def write(self, name: str, text: str) -> None:
        (self.root / name).write_text(text)

    def zestfile(self, source: str) -> None:
        (self.root / "Zestfile.py").write_text(textwrap.dedent(source))

    def zest(self, *args: str) -> subprocess.CompletedProcess:
        exe = Path(sys.executable).with_name("zest")
        return subprocess.run(
            [str(exe), *args], cwd=self.root, env=self.env, capture_output=True, text=True, timeout=120, check=False
        )

    def ran(self) -> set[str]:
        found = set(self.trace.read_text().split()) if self.trace.exists() else set()
        self.trace.unlink(missing_ok=True)
        return found

    def outputs(self, task: str) -> Path:
        (found,) = (self.root / "zest-out" / task).iterdir()
        return found


def settle(project: Project) -> None:
    assert project.zest("top").returncode == 0
    project.ran()


def change_input(project: Project) -> None:
    project.write("in.txt", "two")


def edit_output(project: Project) -> None:
    (project.outputs("a") / "a.txt").write_text("edited by hand")


def remove_outputs(project: Project) -> None:
    shutil.rmtree(project.root / "zest-out")


def remove_fixed(project: Project) -> None:
    (project.root / "gen" / "fixed.txt").unlink()


def remove_entries(project: Project) -> None:
    shutil.rmtree(project.root / ".zest" / "cache")


def change_code(project: Project) -> None:
    project.zestfile(ZESTFILE.replace('trace("a")  # MARK', 'trace("a")\n        width = width + 0'))


def after_a_failure(project: Project) -> None:
    project.write("fail.flag", "")
    project.write("in.txt", "three")
    assert project.zest("a").returncode != 0
    (project.root / "fail.flag").unlink()


def extra_output_file(project: Project) -> None:
    (project.outputs("a") / "extra.txt").write_text("not ours")


CASES = {
    "fresh": (None, ()),
    "nothing changed": (settle, ()),
    "input changed": (lambda p: (settle(p), change_input(p)), ()),
    "parameter changed": (settle, ("width=16",)),
    # Planning checks an output location by its manifest alone and execution checks every file, so a location
    # that was edited by hand shows as restored in the plan and stops the restore unless `--force` is given.
    "output edited": (lambda p: (settle(p), edit_output(p)), ("--force",)),
    "outputs removed": (lambda p: (settle(p), remove_outputs(p)), ()),
    "fixed output removed": (lambda p: (settle(p), remove_fixed(p)), ()),
    "extra file in an output": (lambda p: (settle(p), extra_output_file(p)), ("--force",)),
    "entries removed": (lambda p: (settle(p), remove_entries(p)), ()),
    "code changed": (lambda p: (settle(p), change_code(p)), ()),
    "after a failure": (lambda p: (settle(p), after_a_failure(p)), ()),
    "rerun everything": (settle, ("--rerun",)),
    "rerun one task": (settle, ("--rerun=a",)),
}


@pytest.mark.parametrize("state", CASES, ids=list(CASES))
def test_the_plan_finds_the_outcome_the_run_has(tmp_path, state):
    prepare, flags = CASES[state]
    root = tmp_path / "project"
    root.mkdir()
    project = Project(root)
    if prepare is not None:
        prepare(project)
        project.ran()

    planned = project.zest("top", *flags, "--plan")
    assert planned.returncode == 0, planned.stderr
    assert project.ran() == set(), "--plan doesn't run anything"
    outcomes = dict(ROW.findall(planned.stdout))
    assert {"a", "b", "sim", "fixed", "stamp", "top"} <= outcomes.keys(), planned.stdout

    done = project.zest("top", *flags)
    assert done.returncode == 0, done.stderr
    ran = project.ran()
    for task, outcome in outcomes.items():
        if task == "seeds":
            continue
        if outcome == "run":
            assert task in ran, f"{task} was planned to run, and didn't\n{planned.stdout}"
        elif outcome == "restored":
            assert task not in ran, f"{task} was planned to be restored, and ran\n{planned.stdout}"
