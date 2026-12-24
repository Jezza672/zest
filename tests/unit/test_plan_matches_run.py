"""`--plan` and the run that follows it agree, for every state the cache and the files can be in.

Each case brings a small project into a state, plans, runs, and compares. A task that the plan says would run
has to run, and one the plan says would be restored, skipped or completed has to stay untouched. A task the plan
can't decide yet, because it waits for a run, may do either, but only when a task before it runs. For a task with
several runs, the plan says how many of them run, and that many do.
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
    from zest import Out, always, cached, creates, each, modifies, needs, source

    def trace(name):
        with open(os.environ["TRACE"], "a") as f:
            f.write(name + "\\n")

    @source
    def seeds():
        return [int(x) for x in Path("seeds.txt").read_text().split()]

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
        trace(f"sim:{seed}")
        (out / "s.txt").write_text(str(seed))

    @creates("gen/fixed.txt")
    def fixed():
        trace("fixed")
        Path("gen").mkdir(exist_ok=True)
        Path("gen/fixed.txt").write_text("fixed")

    @always
    def stamp():
        trace("stamp")

    @modifies("m/*.txt")
    def bump():
        trace("bump")
        for path in sorted(Path("m").glob("*.txt")):
            path.write_text(path.read_text() + "x")

    @modifies("n/*.txt")
    def tweak(*, out: Out):
        trace("tweak")
        (out / "t.txt").write_text("t")
        for path in sorted(Path("n").glob("*.txt")):
            path.write_text(path.read_text() + "x")

    @cached(local=["waves/**"])
    def wave(*, out: Out):
        trace("wave")
        (out / "waves").mkdir()
        (out / "waves" / "w.bin").write_text("w")
        (out / "keep.txt").write_text("k")

    def top(
        b_result=needs(b), s=needs(sim), f=needs(fixed), st=needs(stamp), m=needs(bump), w=needs(wave)
    ):
        trace("top")
"""

ROW = re.compile(r"^\s+(\w+)(?: \u00d7 [\d?]+)?\s+(evaluate|restored|run|unknown|skip|complete|stop)\b", re.MULTILINE)
RUNS_OF = re.compile(r"(\d+) of \d+ runs")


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
        self.write("seeds.txt", "1 2")
        (root / "m").mkdir()
        (root / "n").mkdir()
        for name in ("f", "g"):
            self.write(f"m/{name}.txt", "0")
            self.write(f"n/{name}.txt", "0")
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
        """The runs that were traced since the last call, as `<task>` or `<task>:<seed>`."""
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


def remove_entries_and_outputs(project: Project) -> None:
    remove_entries(project)
    shutil.rmtree(project.root / "zest-out")


def change_code(project: Project) -> None:
    project.zestfile(ZESTFILE.replace('trace("a")  # MARK', 'trace("a")\n        width = width + 0'))


def after_a_failure(project: Project) -> None:
    project.write("fail.flag", "")
    project.write("in.txt", "three")
    assert project.zest("a").returncode != 0
    (project.root / "fail.flag").unlink()


def extra_output_file(project: Project) -> None:
    (project.outputs("a") / "extra.txt").write_text("not ours")


def change_code_of_b(project: Project) -> None:
    project.zestfile(ZESTFILE.replace('trace("b")', 'trace("b")\n        y = 1'))


def add_a_sweep_point(project: Project) -> None:
    project.write("seeds.txt", "1 2 3")


def change_a_sweep_point(project: Project) -> None:
    project.write("seeds.txt", "1 4")


def remove_a_local_copy(project: Project) -> None:
    (project.outputs("wave") / "waves" / "w.bin").unlink()


def revert_modified_files(project: Project) -> None:
    for name in ("f", "g"):
        project.write(f"m/{name}.txt", "0")


def revert_one_modified_file(project: Project) -> None:
    project.write("m/f.txt", "0")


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
    # `a` is restored and `b` has to run, so the plan computes b's key from the result of the restored `a`.
    "dependant's code changed": (lambda p: (settle(p), change_code_of_b(p)), ()),
    "sweep point added": (lambda p: (settle(p), add_a_sweep_point(p)), ()),
    "sweep point replaced": (lambda p: (settle(p), change_a_sweep_point(p)), ()),
    "local copy removed": (lambda p: (settle(p), remove_a_local_copy(p)), ()),
    "modified files back to their before state": (lambda p: (settle(p), revert_modified_files(p)), ()),
    "one modified file back to its before state": (lambda p: (settle(p), revert_one_modified_file(p)), ()),
    "modified files back to their before state, entries removed": (
        lambda p: (settle(p), revert_modified_files(p), remove_entries(p)),
        (),
    ),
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
    tasks = {name.partition(":")[0] for name in ran}
    for task, outcome in outcomes.items():
        if task == "seeds":
            continue
        if outcome == "run":
            assert task in tasks, f"{task} was planned to run, and didn't\n{planned.stdout}"
        elif outcome in ("restored", "skip", "complete"):
            assert task not in tasks, f"{task} was planned to be {outcome}, and ran\n{planned.stdout}"
        elif outcome == "unknown":
            first = {t for t, o in outcomes.items() if o == "run"}
            assert first & tasks, f"{task} was planned unknown, but nothing before it ran\n{planned.stdout}"
    assert not tasks & {t for t, o in outcomes.items() if o in ("evaluate", "stop")}
    if outcomes["sim"] == "run":
        points = len(project.root.joinpath("seeds.txt").read_text().split())
        line = next(row for row in planned.stdout.splitlines() if row.split()[:1] == ["sim"])
        found = RUNS_OF.search(line)
        expected = int(found[1]) if found else points
        assert len([r for r in ran if r.startswith("sim:")]) == expected, f"the plan says {line!r}\n{ran}"
    elif outcomes["sim"] == "restored":
        assert not [r for r in ran if r.startswith("sim:")]


@pytest.mark.parametrize(
    ("task", "prepare"),
    [
        ("tweak", remove_entries_and_outputs),
        ("bump", lambda p: (revert_one_modified_file(p), remove_entries(p))),
    ],
    ids=["other outputs gone", "files to complete gone"],
)
def test_the_plan_says_stop_where_the_run_stops(tmp_path, task, prepare):
    root = tmp_path / "project"
    root.mkdir()
    project = Project(root)
    assert project.zest(task).returncode == 0
    project.ran()
    prepare(project)

    planned = project.zest(task, "--plan")
    assert planned.returncode == 0, planned.stderr
    assert dict(ROW.findall(planned.stdout)) == {task: "stop"}, planned.stdout
    done = project.zest(task)
    assert done.returncode != 0
    assert project.ran() == set(), "a stopped run doesn't run the task"


def test_the_plan_skips_a_run_whose_entry_was_evicted_when_its_other_outputs_are_intact(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    project = Project(root)
    assert project.zest("tweak").returncode == 0
    project.ran()
    remove_entries(project)

    planned = project.zest("tweak", "--plan")
    assert planned.returncode == 0, planned.stderr
    assert dict(ROW.findall(planned.stdout)) == {"tweak": "skip"}, planned.stdout
    done = project.zest("tweak")
    assert done.returncode == 0, done.stderr
    assert project.ran() == set(), "a skipped run doesn't run the task"
