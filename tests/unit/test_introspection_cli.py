"""`--why`, `--where` over a fan-out that waits, `--what` and `--log`, as the command line gives them."""

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ZESTFILE = """
    from pathlib import Path
    from zest import Out, always, creates, each, needs

    def gen(spec: Path = Path("spec.txt"), *, out: Out) -> Path:
        print("gen-log-line")
        (out / "gen.txt").write_text(spec.read_text())
        return out / "gen.txt"

    def build(width: int = 8, src: Path = Path("in.txt"), g=needs(gen), *, out: Out):
        print("build-log-line")  # MARK
        (out / "build.txt").write_text(f"{width} {src.read_text()} {g.read_text()}")

    def scan(rtl: Path = Path("rtl"), *, out: Out):
        (out / "scan.txt").write_text(",".join(sorted(p.name for p in rtl.iterdir())))

    @creates("gen/regs.txt")
    def regs(block: str = "uart"):
        Path("gen").mkdir(exist_ok=True)
        Path("gen/regs.txt").write_text(block)

    def flaky(*, out: Out):
        if Path("fail.flag").exists():
            raise SystemExit("flaky fails")
        (out / "f.txt").write_text("f")

    def producer() -> list:
        return [1, 2]

    def sim(seed: int = each(producer), *, out: Out):
        pass

    def other(*, out: Out):
        pass

    def echo(src: Path = Path("in.txt"), *, out: Out):
        print(f"echo saw {src.read_text()}")
        (out / "e.txt").write_text(src.read_text())

    @always
    def stamped(*, out: Out):
        (out / "stamp.txt").write_text("stamp")
"""


class Project:
    """A project directory that `zest` runs in."""

    def __init__(self, root: Path) -> None:
        self.root = root
        home = root.parent / "home"
        home.mkdir(exist_ok=True)
        self.env = {**os.environ, "HOME": str(home), "XDG_CACHE_HOME": str(home / ".cache"), "NO_COLOR": "1"}
        (root / "pyproject.toml").write_text("")
        (root / "spec.txt").write_text("spec")
        (root / "in.txt").write_text("in")
        (root / "rtl").mkdir()
        (root / "rtl" / "alu.sv").write_text("alu")
        (root / "rtl" / "soc.sv").write_text("soc")
        self.zestfile(ZESTFILE)

    def zestfile(self, source: str) -> None:
        (self.root / "Zestfile.py").write_text(textwrap.dedent(source))

    def zest(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        exe = Path(sys.executable).with_name("zest")
        return subprocess.run(
            [str(exe), *args],
            cwd=cwd or self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def built(self, *args: str) -> None:
        done = self.zest(*args)
        assert done.returncode == 0, done.stderr


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return Project(root)


def line_of(done: subprocess.CompletedProcess, task: str) -> str:
    """The row of a task in the output of a command that succeeded."""
    assert done.returncode == 0, done.stderr
    found = next((line for line in done.stdout.splitlines() if line.split()[:1] == [task]), None)
    assert found is not None, f"no row for `{task}` in\n{done.stdout}"
    return found


# --why ---------------------------------------------------------------------------------------------------


def test_why_names_the_file_that_changed(project):
    project.built("build")
    (project.root / "in.txt").write_text("changed")
    done = project.zest("build", "--why")
    assert done.returncode == 0, done.stderr
    assert "in.txt changed since the last run with these parameters" in line_of(done, "build")


def test_why_names_the_parameter_that_differs_from_the_last_run(project):
    project.built("build")
    done = project.zest("build", "width=16", "--why")
    row = line_of(done, "build")
    assert "parameter `width` is 16, was 8" in row
    assert "compared with the last run of `build`, which had other parameters" in row
    assert "since the last run with these parameters" not in row


def test_why_names_the_dependency_that_would_run(project):
    project.built("build")
    (project.root / "spec.txt").write_text("changed")
    done = project.zest("build", "--why")
    assert "spec.txt changed" in line_of(done, "gen")
    assert "`gen`" in line_of(done, "build")


def test_why_names_a_dependency_whose_result_changed(project):
    project.built("build")
    (project.root / "spec.txt").write_text("changed")
    project.built("gen")
    done = project.zest("build", "--why")
    assert "the result of `gen` changed" in line_of(done, "build")


def test_why_names_the_code_when_it_changed(project):
    project.built("build")
    project.zestfile(ZESTFILE.replace('print("build-log-line")  # MARK', 'print("build-log-line")\n        x = 1'))
    done = project.zest("build", "--why")
    assert "the code of `build` or of what it calls changed" in line_of(done, "build")


def test_why_names_the_code_before_the_files_that_changed(project):
    project.built("build")
    (project.root / "in.txt").write_text("changed")
    project.zestfile(ZESTFILE.replace('print("build-log-line")  # MARK', 'print("build-log-line")\n        x = 1'))
    row = line_of(project.zest("build", "--why"), "build")
    assert "the code of `build`" in row and "in.txt changed" in row
    assert row.index("the code of `build`") < row.index("in.txt changed")


def test_why_names_a_parameter_before_a_file_and_says_the_run_had_other_parameters(project):
    project.built("build")
    (project.root / "in.txt").write_text("changed")
    row = line_of(project.zest("build", "width=16", "--why"), "build")
    assert row.index("parameter `width`") < row.index("in.txt changed")


def test_why_names_each_file_that_differs_in_a_directory(project):
    project.built("scan")
    (project.root / "rtl" / "alu.sv").write_text("edited")
    (project.root / "rtl" / "new.sv").write_text("new")
    (project.root / "rtl" / "soc.sv").unlink()
    done = project.zest("scan", "--why")
    reason = line_of(done, "scan")
    for phrase in ("rtl/alu.sv changed", "rtl/new.sv was added", "rtl/soc.sv was removed"):
        assert phrase in reason


def test_plan_names_only_the_first_differences_and_why_names_them_all(project):
    project.built("scan")
    for name in ("a", "b", "c", "d"):
        (project.root / "rtl" / f"{name}.sv").write_text(name)
    planned = line_of(project.zest("scan", "--plan"), "scan")
    explained = line_of(project.zest("scan", "--why"), "scan")
    assert "and 1 more" in planned and "and 1 more" not in explained
    assert all(f"rtl/{name}.sv was added" in explained for name in "abcd")


def test_why_says_when_the_last_run_failed(project):
    (project.root / "fail.flag").write_text("")
    assert project.zest("flaky").returncode != 0
    (project.root / "fail.flag").unlink()
    done = project.zest("flaky", "--why")
    assert "the last run with these parameters failed" in line_of(done, "flaky")


def test_why_and_log_work_after_the_entry_is_deleted(project):
    project.built("build")
    shutil.rmtree(project.root / ".zest" / "cache")
    done = project.zest("build", "--why")
    assert done.returncode == 0, done.stderr
    assert "its cache entry is gone" in line_of(done, "gen")
    log = project.zest("build", "--log")
    assert log.returncode == 0 and "build-log-line" in log.stdout


def test_why_runs_nothing_and_leaves_no_new_outputs(project):
    done = project.zest("build", "--why")
    assert done.returncode == 0, done.stderr
    assert not (project.root / "zest-out").exists()


# --where over a fan-out that waits -----------------------------------------------------------------------


def test_where_lists_what_it_can_and_exits_non_zero_for_a_sweep_that_waits_for_a_task(project):
    done = project.zest("other", "sim", "--where")
    assert done.returncode == 1
    lines = done.stdout.splitlines()
    assert len(lines) == 1 and Path(lines[0]).parent.name == "other"
    assert "the locations of `sim` can't be known until `producer` has run" in done.stderr
    assert "only over a source that needs no task" in done.stderr
    assert "run the task and ask again" not in done.stderr
    assert not (project.root / "zest-out" / "sim").exists()


def test_where_for_only_the_sweep_prints_nothing_and_exits_non_zero(project):
    done = project.zest("sim", "--where")
    assert done.returncode == 1 and done.stdout == ""
    assert "can't be known" in done.stderr


def test_where_with_the_values_given_needs_no_task_to_have_run(project):
    done = project.zest("sim", "seed=3", "--where")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == 1 and Path(lines[0]).is_absolute()
    assert Path(lines[0]).parent.name == "sim" and Path(lines[0]).parent.parent.name == "zest-out"
    other = project.zest("sim", "seed=4", "--where")
    assert other.returncode == 0 and other.stdout != done.stdout
    assert not (project.root / ".zest" / "history").exists(), "producer didn't run"


# --what --------------------------------------------------------------------------------------------------


def where(project: Project, *args: str) -> Path:
    done = project.zest(*args, "--where")
    return Path(done.stdout.strip())


def test_what_names_the_task_and_values_that_made_a_file_and_the_command_that_rebuilds_it(project):
    project.built("build", "width=16")
    location = where(project, "build", "width=16")
    done = project.zest("--what", str(location / "build.txt"))
    assert done.returncode == 0, done.stderr
    assert "was made by build (width=16 src=" in done.stdout
    assert f"rebuild with: zest build width=16 src={project.root / 'in.txt'}" in done.stdout


def test_what_gives_a_directory_the_same_answer_as_a_file_in_it(project):
    project.built("build")
    location = where(project, "build")
    of_directory = project.zest("--what", str(location))
    of_file = project.zest("--what", str(location / "build.txt"))
    assert of_directory.returncode == 0 and of_file.returncode == 0, of_directory.stderr + of_file.stderr
    rebuild = of_directory.stdout.split("\n", 1)[1]
    assert "rebuild with: zest build" in rebuild
    assert rebuild == of_file.stdout.split("\n", 1)[1]


def test_what_finds_a_fixed_place_output(project):
    project.built("regs", "block=pcie")
    done = project.zest("--what", "gen/regs.txt")
    assert "gen/regs.txt was made by regs (block=pcie)" in done.stdout
    assert "rebuild with: zest regs block=pcie" in done.stdout


def test_what_reads_a_path_relative_to_where_zest_was_run(project):
    project.built("regs", "block=pcie")
    (project.root / "elsewhere").mkdir()
    done = project.zest("--what", "../gen/regs.txt", cwd=project.root / "elsewhere")
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith(f"..{os.sep}gen{os.sep}regs.txt was made by regs")


def test_what_still_answers_after_the_entry_is_deleted(project):
    project.built("regs", "block=pcie")
    shutil.rmtree(project.root / ".zest" / "cache")
    done = project.zest("--what", "gen/regs.txt")
    assert "rebuild with: zest regs block=pcie" in done.stdout


def test_what_keeps_the_directory_option_in_the_rebuild_command(project):
    project.built("regs", "block=pcie")
    done = project.zest("-C", str(project.root), "--what", "gen/regs.txt", cwd=project.root.parent)
    assert f"rebuild with: zest -C {project.root} regs block=pcie" in done.stdout


def test_what_refuses_a_file_no_task_produced(project):
    project.built("regs")
    done = project.zest("--what", "in.txt")
    assert done.returncode == 2 and done.stdout == ""
    assert "isn't in the output of any task Zest has run" in done.stderr


def test_what_refuses_a_file_in_an_output_directory_that_the_task_didnt_write(project):
    project.built("build")
    location = where(project, "build")
    (location / "mine.txt").write_text("mine")
    done = project.zest("--what", str(location / "mine.txt"))
    assert done.returncode == 2
    assert "didn't write it" in done.stderr


def test_what_names_the_task_of_an_output_that_stores_no_entry(project):
    project.built("stamped")
    location = where(project, "stamped")
    done = project.zest("--what", str(location / "stamp.txt"))
    assert done.returncode == 0, done.stderr
    assert "was made by stamped" in done.stdout
    assert "rebuild with: zest stamped" in done.stdout


def test_what_gives_the_other_zestfile_in_the_command_for_a_task_of_another_zestfile(project):
    (project.root / "sub").mkdir()
    (project.root / "sub" / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            from zest import Out

            def gen(n: int = 1, *, out: Out):
                (out / "g.txt").write_text(str(n))
            """
        )
    )
    project.built("sub:gen", "n=2")
    location = Path(project.zest("sub:gen", "n=2", "--where").stdout.strip())
    done = project.zest("--what", str(location / "g.txt"))
    assert done.returncode == 0, done.stderr
    assert "rebuild with: zest sub:gen n=2" in done.stdout


def test_what_answers_after_a_later_run_of_the_same_values_replaced_the_history_record(project):
    project.built("build")
    location = where(project, "build")
    (project.root / "in.txt").write_text("edited")
    project.built("build")
    (project.root / "in.txt").write_text("in")
    project.built("build")
    done = project.zest("--what", str(location / "build.txt"))
    assert done.returncode == 0, done.stderr
    assert "was made by build (width=8 src=" in done.stdout
    assert f"rebuild with: zest build width=8 src={project.root / 'in.txt'}" in done.stdout


def test_what_follows_a_symbolic_link_to_an_output_location(project):
    project.built("build")
    location = where(project, "build")
    (project.root / "alias").symlink_to(location, target_is_directory=True)
    done = project.zest("--what", "alias/build.txt")
    assert done.returncode == 0, done.stderr
    assert "was made by build" in done.stdout


def test_what_takes_a_path_and_no_task(project):
    project.built("regs")
    done = project.zest("regs", "--what", "gen/regs.txt")
    assert done.returncode == 2 and done.stdout == ""
    assert "--what" in done.stderr and "no task" in done.stderr


# --log ---------------------------------------------------------------------------------------------------


def test_log_shows_the_run_whose_entry_is_in_the_output_not_the_latest_run_of_the_values(project):
    (project.root / "in.txt").write_text("one")
    project.built("echo")
    (project.root / "in.txt").write_text("two")
    project.built("echo")
    (project.root / "in.txt").write_text("one")
    project.built("echo")  # restores the first run's entry
    done = project.zest("echo", "--log")
    assert done.returncode == 0, done.stderr
    assert "echo saw one" in done.stdout
    assert "echo saw two" not in done.stdout
