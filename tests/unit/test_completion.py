"""`zest __complete`, `zest --completions`, the parameter and choice reports, and the commands that stop after loading."""

import os
import shlex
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
            ("a\nb", "task", ""),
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

REGISTRATION = {
    "bash": "complete -F _zest_complete zest",
    "zsh": "compdef _zest zest",
    "fish": "complete -c zest -f -a '(__zest_complete)'",
}


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_each_script_registers_completion_through_the_complete_command(shell):
    text = completion_scripts.script(shell)
    assert "zest __complete" in text
    assert REGISTRATION[shell] in text.splitlines()


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_the_completions_flag_prints_the_script(shell, capsys):
    assert cli.main(["--completions", shell]) == 0
    assert capsys.readouterr().out == completion_scripts.script(shell)


def test_the_completions_flag_works_outside_a_project(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["--completions", "fish"]) == 0
    assert capsys.readouterr().out == completion_scripts.script("fish")


def test_an_unknown_shell_is_a_usage_error(capsys):
    assert cli.main(["--completions", "powershell"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "powershell" in captured.err
    for shell in ("bash", "zsh", "fish"):
        assert shell in captured.err


def test_the_completions_flag_needs_a_value(capsys):
    assert cli.main(["--completions"]) == 2
    assert capsys.readouterr().out == ""


def test_the_shells_are_the_scripts_there_are():
    assert set(completion_scripts.SHELLS) == {"bash", "zsh", "fish"}


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_each_script_parses_in_its_shell(shell, tmp_path):
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} isn't installed")
    path = tmp_path / f"script.{shell}"
    path.write_text(completion_scripts.script(shell))
    done = subprocess.run([shell, "-n", str(path)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


# The bash script is driven the way bash drives it: COMP_LINE, COMP_POINT and COMP_WORDBREAKS are set, the
# registered function runs, and COMPREPLY is read back, one entry per line.
BASH_DRIVER = r"""
source "$1"
COMP_LINE=$ZEST_LINE
COMP_POINT=${ZEST_POINT:-${#COMP_LINE}}
COMP_WORDBREAKS=${ZEST_WORDBREAKS-$' \t\n"'"'"'><=;|&(:'}
compopt() { echo "$*" >> "$ZEST_COMPOPT_LOG"; }
_zest_complete zest "" ""
if ((${#COMPREPLY[@]})); then printf '%s\n' "${COMPREPLY[@]}"; fi
"""


def press_tab_in_bash(tmp_path, line, bin_dir, point=None, wordbreaks=None):
    if shutil.which("bash") is None:
        pytest.skip("bash isn't installed")
    script = tmp_path / "zest.bash"
    script.write_text(completion_scripts.script("bash"))
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "ZEST_LINE": line,
        "ZEST_POINT": "" if point is None else str(point),
        "ZEST_COMPOPT_LOG": str(tmp_path / "compopt"),
    }
    if wordbreaks is not None:
        env["ZEST_WORDBREAKS"] = wordbreaks
    done = subprocess.run(
        ["bash", "-c", BASH_DRIVER, "_", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=os.getcwd(),
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


@pytest.fixture
def real_zest(tmp_path):
    return Path(sys.executable).parent


@pytest.fixture
def fake_zest(tmp_path):
    """A `zest` on PATH that completes colon values and a second `=`, and records its arguments."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    fake = bin_dir / "zest"
    fake.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$#:$*" > "$FAKE_ZEST_LOG"\n'
        "for last; do :; done\n"
        'case "$last" in\n'
        '  v=a:) printf "v=a:b\\nv=a:c\\n" ;;\n'
        '  e=x=) printf "e=x=1\\ne=x=2\\n" ;;\n'
        '  a:) printf "a:b\\n" ;;\n'
        '  cfg=my*) printf "cfg=my file.txt\\n" ;;\n'
        '  "") printf "a b\\n" ;;\n'
        '  *) printf "dollar$HOME\\n" ;;\n'
        "esac\n"
    )
    fake.chmod(0o755)
    return bin_dir


def test_bash_completes_parameter_names(project, tmp_path, real_zest):
    assert press_tab_in_bash(tmp_path, "zest synth wi", real_zest) == ["width="]


def test_bash_completes_choices_after_the_equals_sign(project, tmp_path, real_zest):
    assert press_tab_in_bash(tmp_path, "zest synth mode=", real_zest) == ["slow", "fast"]
    assert press_tab_in_bash(tmp_path, "zest synth mode=f", real_zest) == ["fast"]


def test_bash_completes_the_word_before_the_cursor(project, tmp_path, real_zest):
    line = "zest synth wi mode=fast"
    assert press_tab_in_bash(tmp_path, line, real_zest, point=len("zest synth wi")) == ["width="]


def test_bash_completes_task_names(project, tmp_path, real_zest):
    assert press_tab_in_bash(tmp_path, "zest s", real_zest) == ["synth", "sim"]
    assert press_tab_in_bash(tmp_path, "zest ", real_zest)[:2] == ["synth", "sim"]


def test_bash_strips_up_to_the_last_colon(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    assert press_tab_in_bash(tmp_path, "zest synth v=a:", fake_zest) == ["b", "c"]
    assert press_tab_in_bash(tmp_path, "zest a:", fake_zest) == ["b"]


def test_bash_strips_up_to_the_last_equals_sign(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    assert press_tab_in_bash(tmp_path, "zest synth e=x=", fake_zest) == ["1", "2"]


def test_bash_quotes_a_file_name_with_a_space_as_one_word(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    reply = press_tab_in_bash(tmp_path, "zest synth cfg=my", fake_zest)
    assert shlex.split(reply[0]) == ["my file.txt"]
    assert len(reply) == 1


def test_bash_quotes_a_dollar_sign(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    monkeypatch.setenv("HOME", "$x")
    reply = press_tab_in_bash(tmp_path, "zest q", fake_zest)
    assert reply == [r"dollar\$x"]


def test_bash_inside_an_open_quote_replaces_everything_after_the_quote(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    assert press_tab_in_bash(tmp_path, 'zest synth "cfg=my', fake_zest) == ["cfg=my file.txt"]
    assert press_tab_in_bash(tmp_path, "zest synth 'cfg=my", fake_zest) == ["cfg=my file.txt"]
    assert press_tab_in_bash(tmp_path, 'zest synth cfg="my', fake_zest) == ["my file.txt"]
    assert press_tab_in_bash(tmp_path, 'zest synth "v=a:', fake_zest) == ["v=a:b", "v=a:c"]


def test_bash_escapes_a_single_quote_inside_single_quotes(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    monkeypatch.setenv("HOME", "it's")
    reply = press_tab_in_bash(tmp_path, "zest synth cfg='q", fake_zest)
    assert reply == ["dollarit'\\''s"]


def test_bash_offers_nothing_when_nothing_matches(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    nothing = tmp_path / "nothing"
    nothing.mkdir()
    (nothing / "zest").write_text("#!/bin/sh\nexit 0\n")
    (nothing / "zest").chmod(0o755)
    assert press_tab_in_bash(tmp_path, "zest zzz", nothing) == []


def test_bash_passes_an_escaped_word_unescaped(tmp_path, fake_zest, monkeypatch):
    log = tmp_path / "log"
    monkeypatch.setenv("FAKE_ZEST_LOG", str(log))
    press_tab_in_bash(tmp_path, r"zest synth cfg=my\ fi", fake_zest)
    assert log.read_text() == "3:__complete synth cfg=my fi\n"
    press_tab_in_bash(tmp_path, 'zest synth "cfg=my fi', fake_zest)
    assert log.read_text() == "3:__complete synth cfg=my fi\n"


def test_bash_passes_an_empty_last_word(tmp_path, fake_zest, monkeypatch):
    log = tmp_path / "log"
    monkeypatch.setenv("FAKE_ZEST_LOG", str(log))
    press_tab_in_bash(tmp_path, "zest synth ", fake_zest)
    assert log.read_text() == "3:__complete synth \n"


def run_shell(shell, source, tmp_path, *args):
    return subprocess.run(
        [shell, *args],
        input=source,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
        check=False,
    )


def test_fish_registers_the_completion(tmp_path):
    if shutil.which("fish") is None:
        pytest.skip("fish isn't installed")
    script = tmp_path / "zest.fish"
    script.write_text(completion_scripts.script("fish"))
    done = run_shell("fish", f"source {script}; complete -c zest\n", tmp_path, "--no-config")
    assert "__zest_complete" in done.stdout, done.stderr


def test_fish_completes_through_the_command(project, tmp_path, real_zest):
    if shutil.which("fish") is None:
        pytest.skip("fish isn't installed")
    script = tmp_path / "zest.fish"
    script.write_text(completion_scripts.script("fish"))
    source = f"set -x PATH {real_zest} $PATH\nsource {script}\ncomplete -C 'zest synth wi'\n"
    done = run_shell("fish", source, tmp_path, "--no-config")
    assert done.stdout.split()[:1] == ["width="], done.stderr


def test_zsh_registers_the_completion(tmp_path):
    if shutil.which("zsh") is None:
        pytest.skip("zsh isn't installed")
    script = tmp_path / "zest.zsh"
    script.write_text(completion_scripts.script("zsh"))
    source = f"autoload -Uz compinit && compinit -u -D\nsource {script}\nprint -r -- $_comps[zest]\n"
    done = run_shell("zsh", source, tmp_path, "-f")
    assert done.stdout.strip() == "_zest", done.stderr


# The zsh function is driven without a terminal: `_describe` is replaced by a function that prints the
# candidates it is given, and `words` and `CURRENT` are set the way zsh sets them for the line.
ZSH_DRIVER = r"""
source "$1"
_describe() { local -a items; items=("${(@P)4}"); print -r -- "describe $2 [${(j:|:)items}] ${(j: :)@[5,-1]}"; }
words=(${(z)ZEST_LINE})
[[ $ZEST_LINE == *' ' ]] && words+=('')
CURRENT=${#words}
_zest
print -r -- "status: $?"
"""


def press_tab_in_zsh(tmp_path, line, bin_dir):
    if shutil.which("zsh") is None:
        pytest.skip("zsh isn't installed")
    script = tmp_path / "zest.zsh"
    script.write_text(completion_scripts.script("zsh").replace("compdef _zest zest", ""))
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "ZEST_LINE": line}
    done = subprocess.run(
        ["zsh", "-f", "-c", ZSH_DRIVER, "_", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


@pytest.fixture
def recording_zest(tmp_path):
    """A `zest` on PATH that logs its arguments and answers with a fixed set of candidates."""
    bin_dir = tmp_path / "recbin"
    bin_dir.mkdir()
    fake = bin_dir / "zest"
    fake.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$#:$*" > "$FAKE_ZEST_LOG"\n'
        'printf "a:b\\tthe colon\\nw=\\ndir/\\nplain\\nback\\\\slash\\n"\n'
    )
    fake.chmod(0o755)
    return bin_dir


def test_zsh_passes_the_unquoted_words_after_zest(tmp_path, recording_zest, monkeypatch):
    log = tmp_path / "log"
    monkeypatch.setenv("FAKE_ZEST_LOG", str(log))
    press_tab_in_zsh(tmp_path, r"zest synth cfg=my\ fi", recording_zest)
    assert log.read_text() == "3:__complete synth cfg=my fi\n"


def test_zsh_escapes_colons_and_backslashes_and_keeps_descriptions(tmp_path, recording_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    out = press_tab_in_zsh(tmp_path, "zest synth ", recording_zest)
    assert out[0] == r"describe zest [a\:b:the colon|plain|back\\slash] ", out


def test_zsh_offers_prefixes_without_a_trailing_space(tmp_path, recording_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    out = press_tab_in_zsh(tmp_path, "zest synth ", recording_zest)
    assert out[1] == "describe zest-prefix [w=|dir/] -S ", out
    assert out[-1] == "status: 0"


def test_zsh_reports_no_match_when_nothing_is_offered(tmp_path):
    nothing = tmp_path / "nothing"
    nothing.mkdir()
    (nothing / "zest").write_text("#!/bin/sh\nexit 0\n")
    (nothing / "zest").chmod(0o755)
    out = press_tab_in_zsh(tmp_path, "zest zzz", nothing)
    assert out == ["status: 1"]


def test_fish_passes_the_words_and_an_empty_last_word(tmp_path, recording_zest, monkeypatch):
    if shutil.which("fish") is None:
        pytest.skip("fish isn't installed")
    log = tmp_path / "log"
    monkeypatch.setenv("FAKE_ZEST_LOG", str(log))
    script = tmp_path / "zest.fish"
    script.write_text(completion_scripts.script("fish"))
    source = f"set -x PATH {recording_zest} $PATH\nsource {script}\n"
    run_shell("fish", source + "complete -C 'zest synth '\n", tmp_path, "--no-config")
    assert log.read_text() == "3:__complete synth \n"
    run_shell("fish", source + "complete -C 'zest synth cfg=my\\ fi'\n", tmp_path, "--no-config")
    assert log.read_text() == "3:__complete synth cfg=my fi\n"
    run_shell("fish", source + 'complete -C "zest synth \'cfg=my fi"\n', tmp_path, "--no-config")
    assert log.read_text() == "3:__complete synth cfg=my fi\n"


def test_bash_leaves_out_the_space_after_a_prefix_only(project, tmp_path, real_zest):
    log = tmp_path / "compopt"
    press_tab_in_bash(tmp_path, "zest synth wi", real_zest)
    assert log.read_text().strip() == "-o nospace"
    log.unlink()
    press_tab_in_bash(tmp_path, "zest synth mode=f", real_zest)
    assert not log.exists()


def test_bash_keeps_a_colon_in_the_value_when_the_shell_doesnt_break_words_at_it(tmp_path, fake_zest, monkeypatch):
    monkeypatch.setenv("FAKE_ZEST_LOG", str(tmp_path / "log"))
    reply = press_tab_in_bash(tmp_path, "zest synth v=a:", fake_zest, wordbreaks=" \t\n=")
    assert reply == ["a:b", "a:c"]
    reply = press_tab_in_bash(tmp_path, "zest a:", fake_zest, wordbreaks=" \t\n")
    assert reply == ["a:b"]
