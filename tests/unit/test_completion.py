"""`zest __complete`, the parameter and choice reports, and the commands that stop after loading."""

import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from zest.frontend import importhook
from zest.surfaces import cli, completion, completion_scripts, reports

ZESTFILE = textwrap.dedent(
    '''
    from pathlib import Path
    from typing import Literal
    from zest import parameter

    @parameter(choices=lambda: ["soc", "alu"])
    def top(name: str = "soc") -> str:
        """Top-level module."""
        return name

    def synth(top, mode: Literal["slow", "fast"] = "fast", width: int = 1, cfg: Path = Path("a.cfg")):
        """Synthesise."""

    def sim(seed: int = 1):
        """Simulate."""

    def _helper():
        pass
    '''
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "Zestfile.py").write_text(ZESTFILE)
    (tmp_path / "cfgs").mkdir()
    (tmp_path / "cfgs" / "x.cfg").write_text("")
    (tmp_path / "cfg.txt").write_text("")
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def words(*typed):
    return [w for w, _, _ in completion.candidates(list(typed), os.getcwd())]


def test_task_names_complete_and_hidden_ones_dont(project):
    assert words("s") == ["synth", "sim"]
    assert words("") == ["synth", "sim"]


def test_parameter_names_complete_for_the_named_tasks(project):
    assert words("synth", "wi") == ["width="]
    assert words("synth", "") == ["synth", "sim", "top=", "mode=", "width=", "cfg="]


def test_choices_complete_after_the_equals_sign(project):
    assert words("synth", "mode=") == ["mode=slow", "mode=fast"]
    assert words("synth", "mode=s") == ["mode=slow"]
    assert words("synth", "top=a") == ["top=alu"]


def test_path_parameters_complete_as_files(project):
    assert words("synth", "cfg=cf") == ["cfg=cfg.txt", "cfg=cfgs/"]
    assert words("synth", "cfg=cfgs/") == ["cfg=cfgs/x.cfg"]


def test_path_parameters_complete_against_the_current_directory(project, monkeypatch):
    (project / "sub").mkdir()
    (project / "sub" / "local.cfg").write_text("")
    monkeypatch.chdir(project / "sub")
    assert words("synth", "cfg=") == ["cfg=local.cfg"]


def test_flags_complete(project):
    assert "--where" in words("--w")
    assert "--help" in words("synth", "--h")


def test_nothing_completes_after_the_dashes(project):
    assert words("sim", "--", "") == []


def test_a_parameter_that_takes_no_value_has_no_choices(project):
    assert words("synth", "width=") == []


def test_the_candidates_are_printed_one_per_line(project, capsys):
    assert completion.run(["synth", "mode="]) == 0
    assert capsys.readouterr().out == "mode=slow\nmode=fast\n"


def test_candidates_with_a_tab_or_newline_are_left_out(project, capsys, monkeypatch):
    monkeypatch.setattr(
        completion,
        "candidates",
        lambda w, c: [
            ("a\tb", "task", ""),
            ("ok", "task", "x\ny"),
            ("fine", "task", "d"),
        ],
    )
    completion.run(["x"])
    assert capsys.readouterr().out == "ok\nfine\td\n"


def test_a_failure_prints_nothing(project, capsys, monkeypatch):
    def boom(w, c):
        raise RuntimeError

    monkeypatch.setattr(completion, "candidates", boom)
    assert completion.run(["x"]) == 0
    assert capsys.readouterr().out == ""


# Reports


def test_the_list_has_a_parameters_section():
    text = reports.task_list(
        [("synth", "Synthesise.")],
        [
            ("top", "soc|alu|fpu|… (42)", "Top-level module", "default soc"),
            ("board", "small|large", "Target board", "default small"),
        ],
    )
    assert text == (
        "Tasks\n  synth  Synthesise.\n\nParameters\n"
        "  top   = soc|alu|fpu|… (42)    Top-level module    default soc\n"
        "  board = small|large           Target board        default small\n"
    )


def test_the_list_has_no_parameters_section_without_parameters():
    assert reports.task_list([("a", "b")]) == "Tasks\n  a  b\n"


def test_help_lists_parameters_outputs_and_pass_through():
    text = reports.task_help(
        "sim",
        "Simulate.\n\nMore.",
        [("seed", "<int>", "", "default 1")],
        ["/p/zest-out/sim/abc"],
        ["args"],
        [("gen", ["a", "b"]), ("c", [])],
    )
    assert "sim — Simulate." in text
    assert "  seed = <int>        default 1" in text
    assert "  needs: gen \u2190 a, b; c" in text
    assert "  outputs: /p/zest-out/sim/abc" in text
    assert "  args: the arguments after `--`" in text


# The commands, end to end


def zest(project, *args):
    exe = Path(sys.executable).with_name("zest")
    return subprocess.run(
        [str(exe), *args],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_a_bad_value_exits_2_before_any_task_runs(project):
    (project / "Zestfile.py").write_text("from pathlib import Path\ndef t(n: int):\n    Path('ran').write_text('x')\n")
    done = zest(project, "t", "n=abc")
    assert done.returncode == 2
    assert "can't use `abc` for `n` of `t`" in done.stderr
    assert not (project / "ran").exists()


def test_where_prints_one_absolute_path_and_runs_nothing(project):
    (project / "Zestfile.py").write_text(
        "from pathlib import Path\nfrom zest import Out\ndef t(n: int = 1, *, out: Out):\n    Path('ran').write_text('x')\n"
    )
    done = zest(project, "t", "--where")
    assert done.returncode == 0
    lines = done.stdout.splitlines()
    assert len(lines) == 1 and os.path.isabs(lines[0]) and "/t/" in lines[0]
    assert not (project / "ran").exists() and not (project / ".zest" / "runs").exists()
    assert zest(project, "t", "n=2", "--where").stdout != done.stdout


def test_help_shows_where_values_come_from(project):
    done = zest(project, "synth", "--help", "width=4")
    assert done.returncode == 0
    assert "from command line: 4" in done.stdout
    assert "default fast" in done.stdout
    assert "Top-level module." in done.stdout


def test_the_list_shows_shared_parameters(project):
    done = zest(project)
    assert "Parameters" in done.stdout and "top = soc|alu" in done.stdout


def test_complete_goes_through_the_command(project):
    done = zest(project, "__complete", "synth", "mode=f")
    assert done.stdout == "mode=fast\n"


def test_parameters_of_dependencies_complete_and_a_choices_function_runs_once_per_parameter(
    project,
):
    (project / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            from zest import needs, parameter

            def _choices():
                with open("calls", "a") as f:
                    f.write("x\\n")
                return ["soc", "alu"]

            @parameter(choices=_choices)
            def top(name: str = "soc") -> str:
                return name

            def dep(depth: int = 1, top: str = "a"):
                pass

            def task(d=needs(dep), width: int = 1):
                pass
            """
        )
    )
    assert sorted(w for w in words("task", "") if w.endswith("=")) == [
        "depth=",
        "top=",
        "width=",
    ]
    (project / "calls").unlink(missing_ok=True)
    assert words("task", "top=") == ["top=soc", "top=alu"]
    assert (project / "calls").read_text() == "x\n"  # `top` of `dep`, once


# --- `zest --completions SHELL` ---------------------------------------------------------------------


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_each_script_registers_completion_through_the_complete_command(shell):
    text = completion_scripts.script(shell)
    assert "zest __complete" in text
    assert re.search(r"complete -F|compdef|complete -c zest", text)


def test_an_unknown_shell_is_a_usage_error(capsys):
    assert cli.main(["--completions", "powershell"]) == 2
    assert "powershell" in capsys.readouterr().err


def test_the_completions_flag_prints_the_script(capsys):
    assert cli.main(["--completions", "bash"]) == 0
    assert capsys.readouterr().out == completion_scripts.script("bash")


@pytest.mark.parametrize(
    ("shell", "check"),
    [("bash", ["bash", "-n"]), ("zsh", ["zsh", "-n"]), ("fish", ["fish", "-n"])],
)
def test_each_script_parses_in_its_shell(shell, check, tmp_path):
    if shutil.which(check[0]) is None:
        pytest.skip(f"{shell} isn't installed")
    path = tmp_path / f"script.{shell}"
    path.write_text(completion_scripts.script(shell))
    done = subprocess.run([*check, str(path)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
