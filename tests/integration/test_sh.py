"""Integration tests for docs/Zestfiles.md, section `## Helpers` / `### sh`.

Each test or class docstring quotes the sentence(s) of the guide that it checks. The doc's
`lint-tool` is replaced by `fake-tool`; `fake-tool argv ...` prints the exact arguments it received
as JSON, so quoting and expansion can be checked.
"""

import subprocess
from pathlib import Path

HEAD = """
    import json
    import os
    from pathlib import Path
    from zest import sh, Out
    from zest_testing import record
"""


def argv_zestfile(command: str, setup: str = "") -> str:
    """A Zestfile whose `t` task runs `command` (a t-string, in source form) and records the arguments
    that `fake-tool argv` received."""
    body = "\n".join("        " + line for line in setup.splitlines())
    return (
        HEAD
        + "\n    def t():\n"
        + (body + "\n" if body else "")
        + f"        result = sh({command})\n"
        + '        record("argv", argv=json.loads(result.out))\n'
    )


def received(project) -> list[str]:
    events = project.events("argv")
    assert len(events) == 1, "the task did not reach the point of recording the arguments"
    return events[0]["argv"]


class TestResult:
    """ "`sh` runs a shell command. ... result = sh("echo hello") / result.out # captured stdout /
    result.err # captured stderr / result.code # exit code" """

    ZESTFILE = (
        HEAD
        + """
    def t():
        result = sh("fake-tool print hello")
        record("done", out=result.out, err=result.err, code=result.code)
        result = sh("fake-tool stderr oops")
        record("done2", out=result.out, err=result.err, code=result.code)
"""
    )

    def test_runs_the_command(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("t")
        assert r.ok, r
        assert [e["command"] for e in project.events("fake-tool")] == ["print", "stderr"]

    def test_out_is_captured_stdout(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("t").ok
        done = project.events("done")[0]
        assert done["out"].strip() == "hello"
        assert done["err"] == ""

    def test_err_is_captured_stderr(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("t").ok
        done = project.events("done2")[0]
        assert done["err"].strip() == "oops"
        assert done["out"] == ""

    def test_code_is_the_exit_code(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("t").ok
        assert project.events("done")[0]["code"] == 0


class TestExitCode:
    """ "A non-zero exit code raises an exception, so the task fails. Pass `check=False` to handle the
    exit code yourself." """

    def test_non_zero_exit_fails_the_task(self, project):
        project.zestfile(
            HEAD
            + """
    def t():
        sh("fake-tool exit 3")
        record("after")
"""
        )
        r = project.zest("t")
        assert not r.ok, r
        assert project.count("after") == 0

    def test_non_zero_exit_fails_dependants(self, project):
        project.zestfile(
            HEAD
            + """
    from zest import needs

    def bad():
        sh("fake-tool exit 3")

    def user(x=needs(bad)):
        record("user")
"""
        )
        assert not project.zest("user").ok
        assert len(project.events("fake-tool")) == 1, "the failing command must have run"
        assert project.count("user") == 0

    def test_check_false_lets_the_task_handle_it(self, project):
        project.zestfile(
            HEAD
            + """
    def t():
        result = sh("fake-tool exit 3", check=False)
        record("after", code=result.code)
"""
        )
        r = project.zest("t")
        assert r.ok, r
        assert project.events("after")[0]["code"] == 3

    def test_check_false_still_captures_output(self, project):
        project.zestfile(
            HEAD
            + """
    def t():
        result = sh("fake-tool print partial && fake-tool exit 2", check=False)
        record("after", code=result.code, out=result.out)
"""
        )
        r = project.zest("t")
        assert r.ok, r
        event = project.events("after")[0]
        assert event["code"] == 2 and event["out"].strip() == "partial"


class TestOptions:
    """ "`cwd=` sets the working directory for the command. `env=` adds variables to the environment the
    command inherits. A value of `None` removes a variable. `shell=` chooses the shell. Otherwise the
    system default is used." """

    def test_cwd_sets_the_working_directory(self, project):
        project.zestfile(
            HEAD
            + """
    def t():
        result = sh("fake-tool pwd", cwd=Path("sub dir"))
        record("pwd", pwd=result.out.strip())
"""
        )
        project.path("sub dir").mkdir()
        r = project.zest("t")
        assert r.ok, r
        assert Path(project.events("pwd")[0]["pwd"]).resolve() == project.path("sub dir").resolve()

    def test_cwd_accepts_an_output_directory(self, project):
        """The doc's examples run `sh(..., cwd=out)`."""
        project.zestfile(
            HEAD
            + """
    def t(*, out: Out):
        sh("fake-tool write made.txt hi", cwd=out)
        record("out", out=str(out))
"""
        )
        r = project.zest("t")
        assert r.ok, r
        out = Path(project.events("out")[0]["out"])
        assert (out / "made.txt").read_text() == "hi"

    def test_env_adds_to_the_inherited_environment(self, project):
        """ "`env=` adds variables to the environment the command inherits." """
        project.zestfile(
            HEAD
            + """
    def t():
        result = sh("fake-tool getenv MY_VAR && fake-tool getenv INHERITED_VAR", env={"MY_VAR": "from-env-arg"})
        record("got", value=result.out.split())
"""
        )
        r = project.zest("t", env={"INHERITED_VAR": "from-parent"})
        assert r.ok, r
        assert project.events("got")[0]["value"] == ["from-env-arg", "from-parent"]

    def test_env_none_removes_a_variable(self, project):
        """ "A value of `None` removes a variable." """
        project.zestfile(
            HEAD
            + """
    def t():
        before = sh("fake-tool getenv INHERITED_VAR").out.strip()
        after = sh("fake-tool getenv INHERITED_VAR", env={"INHERITED_VAR": None}).out.strip()
        record("got", before=before, after=after)
"""
        )
        r = project.zest("t", env={"INHERITED_VAR": "from-parent"})
        assert r.ok, r
        event = project.events("got")[0]
        assert event["before"] == "from-parent" and event["after"] == ""

    def test_default_environment_is_not_polluted(self, project):
        project.zestfile(
            HEAD
            + """
    def t():
        result = sh("fake-tool getenv MY_VAR")
        record("got", value=result.out.strip())
"""
        )
        assert project.zest("t").ok
        assert project.events("got")[0]["value"] == ""

    def test_shell_chooses_the_shell(self, project):
        wrapper = project.write(
            "my-shell",
            """
            #!/bin/sh
            echo used >> "$(dirname "$0")/my-shell-used"
            exec /bin/sh "$@"
        """,
        )
        wrapper.chmod(0o755)
        project.zestfile(
            HEAD
            + f'''
    def t():
        result = sh("fake-tool print through-shell", shell="{wrapper}")
        record("got", value=result.out.strip())
'''
        )
        r = project.zest("t")
        assert r.ok, r
        assert project.events("got")[0]["value"] == "through-shell"
        assert project.path("my-shell-used").exists()

    def test_default_shell_is_used_otherwise(self, project):
        """Shell syntax works without `shell=`."""
        project.zestfile(
            HEAD
            + """
    def t():
        result = sh("fake-tool print a && fake-tool print b")
        record("got", value=result.out.split())
"""
        )
        r = project.zest("t")
        assert r.ok, r
        assert project.events("got")[0]["value"] == ["a", "b"]


class TestOutputHandling:
    """ "Its output is forwarded to the terminal (unless `quiet=True`) and is also captured in the
    task's log." """

    ZESTFILE = (
        HEAD
        + """
    def loud():
        sh("fake-tool print LOUD-OUTPUT-1")
        sh("fake-tool stderr LOUD-ERROR-1")

    def quiet():
        result = sh("fake-tool print QUIET-OUTPUT-2", quiet=True)
        sh("fake-tool stderr QUIET-ERROR-2", quiet=True)
        record("quiet", out=result.out.strip())
"""
    )

    def test_output_is_forwarded_to_the_terminal(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("loud")
        assert r.ok, r
        assert "LOUD-OUTPUT-1" in r.output
        assert "LOUD-ERROR-1" in r.output

    def test_output_is_captured_in_the_log(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("loud").ok
        assert len(project.events("fake-tool")) == 2
        r = project.zest("loud", "--log")
        assert r.ok, r
        assert "LOUD-OUTPUT-1" in r.output
        assert len(project.events("fake-tool")) == 2, "--log shows the earlier log; it doesn't run the task again"

    def test_quiet_does_not_forward_to_the_terminal(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("quiet")
        assert r.ok, r
        assert project.count("quiet") == 1, "the task and its commands must have run"
        assert len(project.events("fake-tool")) == 2
        assert "QUIET-OUTPUT-2" not in r.output
        assert "QUIET-ERROR-2" not in r.output

    def test_quiet_output_is_still_captured_in_the_result(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("quiet").ok
        assert project.events("quiet")[0]["out"] == "QUIET-OUTPUT-2"

    def test_quiet_output_is_still_in_the_log(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("quiet").ok
        r = project.zest("quiet", "--log")
        assert r.ok, r
        assert "QUIET-OUTPUT-2" in r.output
        assert project.count("quiet") == 1, "--log must not run the task again"


class TestTemplateStrings:
    """ "Use a t-string to put values into a command. `sh` quotes each value for you, and expands a list
    (or any other iterable) into separate arguments" """

    def test_the_docs_example(self, project):
        """ "sh(t"lint-tool --top {top} {srcs}") # runs: lint-tool --top soc 'rtl/a b.sv' rtl/c.sv" """
        project.zestfile(
            argv_zestfile(
                't"fake-tool argv --top {top} {srcs}"',
                'top = "soc"\nsrcs = [Path("rtl/a b.sv"), Path("rtl/c.sv")]',
            )
        )
        r = project.zest("t")
        assert r.ok, r
        assert received(project) == ["--top", "soc", "rtl/a b.sv", "rtl/c.sv"]

    def test_value_with_spaces_stays_one_argument(self, project):
        project.zestfile(argv_zestfile('t"fake-tool argv {v}"', 'v = "two words"'))
        assert project.zest("t").ok
        assert received(project) == ["two words"]

    def test_shell_metacharacters_are_quoted(self, project):
        project.zestfile(argv_zestfile('t"fake-tool argv {v}"', 'v = "a; touch pwned && $HOME `echo x` *"'))
        assert project.zest("t").ok
        assert received(project) == ["a; touch pwned && $HOME `echo x` *"]
        assert not project.path("pwned").exists()

    def test_quote_characters_in_a_value(self, project):
        project.zestfile(argv_zestfile('t"fake-tool argv {v}"', 'v = "it\'s a \\"test\\""'))
        assert project.zest("t").ok
        assert received(project) == ['it\'s a "test"']

    def test_empty_string_is_an_argument(self, project):
        project.zestfile(argv_zestfile('t"fake-tool argv a {v} b"', 'v = ""'))
        assert project.zest("t").ok
        assert received(project) == ["a", "", "b"]

    def test_non_string_values(self, project):
        project.zestfile(argv_zestfile('t"fake-tool argv {n} {p}"', 'n = 42\np = Path("x y/z.txt")'))
        assert project.zest("t").ok
        assert received(project) == ["42", "x y/z.txt"]

    def test_list_expands_into_separate_arguments(self, project):
        project.zestfile(argv_zestfile('t"fake-tool argv {items}"', 'items = ["one", "two words", "three"]'))
        assert project.zest("t").ok
        assert received(project) == ["one", "two words", "three"]

    def test_other_iterables_expand_too(self, project):
        """ "(or any other iterable)" """
        project.zestfile(
            argv_zestfile(
                't"fake-tool argv {a} {b} {c}"', 'a = ("t1", "t 2")\nb = (x for x in ["g1", "g 2"])\nc = {"d k": 1}'
            )
        )
        assert project.zest("t").ok
        assert received(project) == ["t1", "t 2", "g1", "g 2", "d k"]

    def test_empty_list_expands_to_nothing(self, project):
        project.zestfile(argv_zestfile('t"fake-tool argv a {items} b"', "items = []"))
        assert project.zest("t").ok
        assert received(project) == ["a", "b"]

    def test_list_in_the_middle_with_other_values(self, project):
        project.zestfile(
            argv_zestfile('t"fake-tool argv --x {x} {items} --y {y}"', 'x = "1 2"\nitems = ["a", "b"]\ny = "z"')
        )
        assert project.zest("t").ok
        assert received(project) == ["--x", "1 2", "a", "b", "--y", "z"]


class TestQuotingWarnings:
    """ "Don't put quotes around values yourself. A plain string is fine for a command that has no
    values put into it. Zest warns when a Zestfile passes `sh` an f-string with values in it, or puts
    quotes around a value in a t-string, because both usually mean the quoting is wrong." """

    # "Warnings go to stderr, start with `warning:`, and don't change the exit status."

    def _run(self, project, command: str, setup: str = ""):
        project.zestfile(argv_zestfile(command, setup))
        r = project.zest("t")
        # A warning doesn't change the exit status; the command still runs, which also keeps a
        # "no warning" result from being a vacuous pass.
        assert r.ok, r
        received(project)
        return r

    def test_f_string_with_a_value_warns(self, project):
        r = self._run(project, 'f"fake-tool argv {v}"', 'v = "x"')
        assert "warning:" in r.err, r

    def test_quotes_around_a_value_in_a_t_string_warn(self, project):
        r = self._run(project, "t\"fake-tool argv '{v}'\"", 'v = "x"')
        assert "warning:" in r.err, r

    def test_double_quotes_around_a_value_in_a_t_string_warn(self, project):
        r = self._run(project, 't"fake-tool argv \\"{v}\\""', 'v = "x"')
        assert "warning:" in r.err, r

    def test_plain_string_does_not_warn(self, project):
        r = self._run(project, '"fake-tool argv plain"')
        assert r.ok, r
        assert "warning:" not in r.output.lower(), r

    def test_correct_t_string_does_not_warn(self, project):
        r = self._run(project, 't"fake-tool argv {v}"', 'v = "x"')
        assert r.ok, r
        assert "warning:" not in r.output.lower(), r

    def test_f_string_without_values_does_not_warn(self, project):
        """ "an f-string with values in it" - one with no values in it is the same as a plain string."""
        r = self._run(project, 'f"fake-tool argv plain"')
        assert r.ok, r
        assert "warning:" not in r.output.lower(), r

    def test_quotes_not_around_a_value_do_not_warn(self, project):
        """A quoted literal that holds no value is fine."""
        r = self._run(project, "t\"fake-tool argv 'literal text' {v}\"", 'v = "x"')
        assert r.ok, r
        assert "warning:" not in r.output.lower(), r


class TestProcessesLeftBehind:
    """ "When a task returns, Zest stops any process it left running, such as a daemon a command started, and
    warns that it did." """

    def _daemon_zestfile(self, project, ending: str) -> None:
        project.zestfile(
            HEAD
            + f"""
    def daemon():
        sh("setsid sleep 300 > /dev/null 2>&1 & echo $! > daemon.pid")
        {ending}
"""
        )

    def test_a_daemon_is_stopped_with_a_warning(self, project):
        self._daemon_zestfile(project, "record('done')")
        r = project.zest("daemon")
        assert r.ok, r
        assert "left 1 process running" in r.output and "stopped them" in r.output, r
        assert not _alive(int(project.read("daemon.pid")))

    def test_a_task_that_fails_leaves_nothing_running_either(self, project):
        self._daemon_zestfile(project, "raise RuntimeError('boom')")
        r = project.zest("daemon")
        assert not r.ok, r
        assert "left 1 process running" in r.output, r
        assert not _alive(int(project.read("daemon.pid")))

    def test_a_task_that_leaves_nothing_running_gets_no_warning(self, project):
        project.zestfile(HEAD + "\n    def quiet():\n        sh('true')\n")
        r = project.zest("quiet")
        assert r.ok, r
        assert "left" not in r.output, r


def _alive(pid: int) -> bool:
    """Say whether a process is running, a process that has exited and waits to be collected not counting."""
    found = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    state = found.stdout.strip()
    return bool(state) and not state.startswith("Z")
