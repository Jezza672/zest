"""Integration tests for docs/Zestfiles.md, section `# Sources`.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _resolved(paths) -> set[Path]:
    return {Path(p).resolve() for p in paths}


# Drives the completion script that `zest --completions bash` prints, the way bash
# does when you press Tab after typing `$ZEST_LINE`, and prints the candidates.
_BASH_COMPLETE = r"""
eval "$(zest --completions bash)" || exit 90
spec=$(complete -p zest 2>/dev/null) || { echo "no bash completion registered for zest" >&2; exit 91; }
read -a COMP_WORDS <<< "$ZEST_LINE"
case "$ZEST_LINE" in *" ") COMP_WORDS+=("") ;; esac
COMP_CWORD=$(( ${#COMP_WORDS[@]} - 1 ))
COMP_LINE="$ZEST_LINE"
COMP_POINT=${#COMP_LINE}
cur="${COMP_WORDS[COMP_CWORD]}"
prev="${COMP_WORDS[COMP_CWORD-1]}"
case "$spec" in
  *" -F "*)
    func=${spec#* -F }; func=${func%% *}
    "$func" zest "$cur" "$prev"
    printf '%s\n' "${COMPREPLY[@]}" ;;
  *" -C "*)
    cmd=${spec#* -C }; cmd=${cmd% zest}
    export COMP_LINE COMP_POINT
    eval "$cmd zest \"\$cur\" \"\$prev\"" ;;
  *) echo "unsupported completion spec: $spec" >&2; exit 92 ;;
esac
"""


def _tab_complete(project, line: str) -> subprocess.CompletedProcess:
    """Press Tab after `line` in bash, using the script from `zest --completions bash`.

    The candidates are printed one per line on stdout.
    """
    # ASSUMPTION: the bash script registers its completion with `complete -F <function> zest`
    # or `complete -C <command> zest`, as bash completion scripts generally do, and finds
    # `zest` on PATH.
    zest_bin = Path(sys.executable).parent
    env = {**project.env, "PATH": f"{zest_bin}{os.pathsep}{project.env['PATH']}", "ZEST_LINE": line}
    return subprocess.run(
        ["bash", "-c", _BASH_COMPLETE],
        cwd=project.root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# What a source is
# ---------------------------------------------------------------------------


class TestSourceEvaluatedEveryInvocationNeverCached:
    """ "A source is an input that is evaluated on every invocation and isn't cached." """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, source, Out
        from zest_testing import record

        _HERE = Path(__file__).parent

        @source
        def settings() -> str:
            record("settings")
            return (_HERE / "settings.txt").read_text().strip()

        def build(value=needs(settings), *, out: Out) -> Path:
            record("build", value=value)
            (out / "value.txt").write_text(value)
            return out / "value.txt"

        def check(value=needs(settings)):
            record("check", value=value)
    """

    def test_evaluated_on_every_invocation(self, project):
        """ "evaluated on every invocation" - even when the task that needs it is cached."""
        project.zestfile(self.ZESTFILE)
        project.write("settings.txt", "fast\n")
        for _ in range(3):
            r = project.zest("build")
            assert r.ok, r
        assert project.count("settings") == 3
        assert project.count("build") == 1

    def test_result_is_never_reused_from_an_earlier_invocation(self, project):
        """ "isn't cached": each invocation sees the source's current result."""
        project.zestfile(self.ZESTFILE)
        project.write("settings.txt", "fast\n")
        assert project.zest("check").ok
        project.write("settings.txt", "slow\n")
        r = project.zest("check")
        assert r.ok, r
        assert [e["value"] for e in project.events("check")] == ["fast", "slow"]

    def test_shared_source_evaluated_once_per_invocation(self, project):
        """ "evaluated on every invocation": once, however many tasks in the invocation need it."""
        # ASSUMPTION: like any shared dependency ("a dependency shared by two of the tasks
        # runs only once"), a source needed by two tasks is evaluated once per invocation.
        project.zestfile(self.ZESTFILE)
        project.write("settings.txt", "fast\n")
        r = project.zest("build", "check")
        assert r.ok, r
        assert project.count("settings") == 1
        assert project.count("build") == 1
        assert project.count("check") == 1


class TestSourceResultDecidesRerun:
    """ "Its result decides whether the tasks that depend on it need to re-run." """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, source, Out
        from zest_testing import record

        _HERE = Path(__file__).parent

        @source
        def settings() -> str:
            record("settings")
            return (_HERE / "settings.txt").read_text().strip()

        def build(value=needs(settings), *, out: Out) -> Path:
            record("build", value=value)
            (out / "value.txt").write_text(value)
            return out / "value.txt"
    """

    def test_unchanged_result_does_not_rerun_dependants(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("settings.txt", "fast\n")
        assert project.zest("build").ok
        # Rewriting the file with the same text leaves the source's result unchanged.
        project.write("settings.txt", "fast\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("settings") == 2
        assert project.count("build") == 1

    def test_changed_result_reruns_dependants(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("settings.txt", "fast\n")
        assert project.zest("build").ok
        project.write("settings.txt", "slow\n")
        r = project.zest("build")
        assert r.ok, r
        assert [e["value"] for e in project.events("build")] == ["fast", "slow"]
        assert (project.out_dir("build") / "value.txt").read_text() == "slow"


# ---------------------------------------------------------------------------
# Static sources
# ---------------------------------------------------------------------------


class TestStaticSource:
    """ "# A static source: files and globs, relative to this Zestfile.
    configs = source("config.toml", "configs/*.yaml")" """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, source, Out
        from zest_testing import record

        configs = source("config.toml", "configs/*.yaml")

        def build(files=needs(configs), *, out: Out) -> Path:
            files = list(files)
            record("build", files=[str(f) for f in files])
            (out / "count.txt").write_text(str(len(files)))
            return out / "count.txt"
    """

    def _files(self, project, base="."):
        project.write(f"{base}/config.toml", "name = 'x'\n")
        project.write(f"{base}/configs/a.yaml", "a: 1\n")
        project.write(f"{base}/configs/b.yaml", "b: 2\n")
        project.write(f"{base}/configs/readme.txt", "not yaml\n")
        project.write(f"{base}/configs/nested/deep.yaml", "c: 3\n")

    def test_task_receives_the_listed_file_and_the_glob_matches(self, project):
        project.zestfile(self.ZESTFILE)
        self._files(project)
        r = project.zest("build")
        assert r.ok, r
        (event,) = project.events("build")
        # `*` doesn't cross directories, so configs/nested/deep.yaml isn't matched.
        assert _resolved(event["files"]) == _resolved(
            [project.path("config.toml"), project.path("configs/a.yaml"), project.path("configs/b.yaml")]
        )

    def test_result_is_a_list_of_absolute_paths_in_argument_order(self, project):
        """ "Each argument's files in turn, sorted within the argument": a file that several arguments match is
        listed once, at its first place, so a file written first stays first."""
        project.zestfile("""
            from pathlib import Path
            from zest import needs, source
            from zest_testing import record

            configs = source("configs/z.yaml", "configs/*.yaml", "config.toml")

            def show(files=needs(configs)):
                record("show", is_list=isinstance(files, list),
                       all_paths=all(isinstance(f, Path) for f in files),
                       files=[str(f) for f in files])
        """)
        self._files(project)
        project.write("configs/z.yaml", "z: 1\n")
        r = project.zest("show")
        assert r.ok, r
        (event,) = project.events("show")
        assert event["is_list"] and event["all_paths"]
        files = [Path(f) for f in event["files"]]
        assert all(f.is_absolute() for f in files)
        assert [f.resolve() for f in files] == [
            project.path(p).resolve() for p in ("configs/z.yaml", "configs/a.yaml", "configs/b.yaml", "config.toml")
        ]

    def test_paths_are_relative_to_the_zestfile(self, project):
        """ "relative to this Zestfile" - not to the directory `zest` was run from."""
        project.zestfile(self.ZESTFILE, dir="hw")
        self._files(project, "hw")
        # Decoys next to where zest is run, and above the Zestfile.
        project.write("hw/sub/config.toml", "decoy\n")
        project.write("hw/sub/configs/decoy.yaml", "decoy\n")
        project.write("config.toml", "decoy\n")
        r = project.zest("build", cwd="hw/sub")
        assert r.ok, r
        (event,) = project.events("build")
        assert _resolved(event["files"]) == _resolved(
            [project.path("hw/config.toml"), project.path("hw/configs/a.yaml"), project.path("hw/configs/b.yaml")]
        )

    def test_editing_a_listed_file_reruns_dependants(self, project):
        """ "Its result decides whether the tasks that depend on it need to re-run." """
        project.zestfile(self.ZESTFILE)
        self._files(project)
        assert project.zest("build").ok
        project.write("configs/a.yaml", "a: 100\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2

    def test_rewriting_identical_content_does_not_rerun(self, project):
        """ "Its result decides whether the tasks that depend on it need to re-run." """
        project.zestfile(self.ZESTFILE)
        self._files(project)
        assert project.zest("build").ok
        project.write("configs/a.yaml", "a: 1\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 1

    def test_new_file_matching_the_glob_reruns_dependants(self, project):
        """ "evaluated on every invocation" - so a new file matching the glob is seen."""
        project.zestfile(self.ZESTFILE)
        self._files(project)
        assert project.zest("build").ok
        project.write("configs/c.yaml", "c: 1\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2
        assert project.path("configs/c.yaml").resolve() in _resolved(project.events("build")[-1]["files"])

    def test_new_file_not_matching_does_not_rerun(self, project):
        """ "Its result decides whether the tasks that depend on it need to re-run." """
        project.zestfile(self.ZESTFILE)
        self._files(project)
        assert project.zest("build").ok
        project.write("configs/notes.txt", "unrelated\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 1


# ---------------------------------------------------------------------------
# Dynamic sources
# ---------------------------------------------------------------------------


class TestDynamicSource:
    """ "# A dynamic source: a function, evaluated on every invocation.
    @source
    def design_files(top: str) -> list[Path]:"
    "A task uses a source the same way it uses any other dependency, e.g. `srcs=needs(design_files)`." """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, source, Out
        from zest_testing import record

        _HERE = Path(__file__).parent

        def _find_design_files(top: str) -> list[Path]:
            return sorted((_HERE / "rtl" / top).glob("*.sv"))

        @source
        def design_files(top: str) -> list[Path]:
            \"\"\"Every source file reachable from `top`.\"\"\"
            record("design_files", top=top)
            return _find_design_files(top)

        def synth(top: str, srcs=needs(design_files), *, out: Out) -> Path:
            record("synth", top=top, srcs=[str(s) for s in srcs])
            (out / "netlist.v").write_text(top)
            return out / "netlist.v"
    """

    def _rtl(self, project):
        project.write("rtl/alu/alu.sv", "module alu;\n")
        project.write("rtl/alu/adder.sv", "module adder;\n")
        project.write("rtl/soc/soc.sv", "module soc;\n")

    def test_dependant_receives_the_return_value(self, project):
        project.zestfile(self.ZESTFILE)
        self._rtl(project)
        r = project.zest("synth", "top=alu")
        assert r.ok, r
        (event,) = project.events("synth")
        assert _resolved(event["srcs"]) == _resolved([project.path("rtl/alu/adder.sv"), project.path("rtl/alu/alu.sv")])

    def test_source_takes_parameters(self, project):
        """ "A source can take parameters ... just like a task." """
        project.zestfile(self.ZESTFILE)
        self._rtl(project)
        assert project.zest("synth", "top=alu").ok
        assert project.zest("synth", "top=soc").ok
        assert [e["top"] for e in project.events("design_files")] == ["alu", "soc"]
        assert _resolved(project.events("synth")[-1]["srcs"]) == _resolved([project.path("rtl/soc/soc.sv")])

    def test_evaluated_every_invocation_dependant_cached(self, project):
        """ "evaluated on every invocation" """
        project.zestfile(self.ZESTFILE)
        self._rtl(project)
        assert project.zest("synth", "top=alu").ok
        r = project.zest("synth", "top=alu")
        assert r.ok, r
        assert project.count("design_files") == 2
        assert project.count("synth") == 1

    def test_new_file_in_result_reruns_dependant(self, project):
        """ "Its result decides whether the tasks that depend on it need to re-run." """
        project.zestfile(self.ZESTFILE)
        self._rtl(project)
        assert project.zest("synth", "top=alu").ok
        project.write("rtl/alu/mul.sv", "module mul;\n")
        r = project.zest("synth", "top=alu")
        assert r.ok, r
        assert project.count("synth") == 2

    def test_content_of_returned_paths_counts(self, project):
        """ "Its result decides whether the tasks that depend on it need to re-run." and, from Caching,
        "The content of any `Path` it receives, whether from a parameter, a source or a dependency." """
        project.zestfile(self.ZESTFILE)
        self._rtl(project)
        assert project.zest("synth", "top=alu").ok
        project.write("rtl/alu/alu.sv", "module alu; // edited\n")
        r = project.zest("synth", "top=alu")
        assert r.ok, r
        assert project.count("synth") == 2

    def test_change_to_files_outside_result_does_not_rerun(self, project):
        """ "the tasks that depend on it only rerun when its result changes." """
        project.zestfile(self.ZESTFILE)
        self._rtl(project)
        assert project.zest("synth", "top=alu").ok
        project.write("rtl/soc/soc.sv", "module soc; // edited\n")
        r = project.zest("synth", "top=alu")
        assert r.ok, r
        assert project.count("synth") == 1


class TestSourceUsesNeeds:
    """ "A source can take parameters and use `needs` just like a task." """

    def test_source_needs_a_task(self, project):
        project.zestfile("""
            from pathlib import Path
            from zest import needs, source, Out
            from zest_testing import record

            def manifest(*, out: Out) -> Path:
                record("manifest")
                path = out / "files.txt"
                path.write_text("a.sv\\nb.sv\\n")
                return path

            @source
            def listed(m=needs(manifest)) -> list[str]:
                record("listed")
                return m.read_text().split()

            def build(names=needs(listed), *, out: Out) -> Path:
                record("build", names=names)
                (out / "names.txt").write_text(" ".join(names))
                return out / "names.txt"
        """)
        assert project.zest("build").ok
        r = project.zest("build")
        assert r.ok, r
        assert project.events("build")[0]["names"] == ["a.sv", "b.sv"]
        assert project.count("manifest") == 1
        assert project.count("listed") == 2
        assert project.count("build") == 1

    def test_source_needs_another_source_with_parameter(self, project):
        project.zestfile("""
            from zest import needs, source
            from zest_testing import record

            @source
            def block_dir(block: str) -> str:
                record("block_dir", block=block)
                return f"rtl/{block}"

            @source
            def block_files(d=needs(block_dir)) -> list[str]:
                record("block_files", d=d)
                return [f"{d}/top.sv"]

            def show(files=needs(block_files)):
                record("show", files=files)
        """)
        r = project.zest("show", "block=uart")
        assert r.ok, r
        assert project.events("block_dir")[0]["block"] == "uart"
        assert project.events("block_files")[0]["d"] == "rtl/uart"
        assert project.events("show")[0]["files"] == ["rtl/uart/top.sv"]

    def test_decorator_form_on_a_tool_version_source(self, project):
        """ "@source
        def tool_version() -> str:
            return sh("synth-tool --version", quiet=True).out"
        with "@needs(tool_version)" on the task, from the Output directories example."""
        project.zestfile("""
            from pathlib import Path
            from zest import needs, source, sh, Out
            from zest_testing import record

            @source
            def tool_version() -> str:
                record("tool_version")
                return sh("fake-tool version", quiet=True).out

            @needs(tool_version)
            def synth(*, out: Out) -> Path:
                record("synth")
                (out / "netlist.v").write_text("netlist\\n")
                return out / "netlist.v"
        """)
        assert project.zest("synth", env={"FAKE_TOOL_VERSION": "1.0"}).ok
        assert project.zest("synth", env={"FAKE_TOOL_VERSION": "1.0"}).ok
        assert project.count("synth") == 1
        r = project.zest("synth", env={"FAKE_TOOL_VERSION": "2.0"})
        assert r.ok, r
        assert project.count("synth") == 2
        assert project.count("tool_version") == 3


# ---------------------------------------------------------------------------
# @source = @always + @hidden
# ---------------------------------------------------------------------------


class TestSourceIsAlwaysPlusHidden:
    """ "`@source` behaves like `@always` plus `@hidden`: the source is evaluated every time, but the
    tasks that depend on it only rerun when its result changes." """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, source, Out
        from zest_testing import record

        _HERE = Path(__file__).parent

        configs = source("config.toml")

        @source
        def tool_version() -> str:
            record("tool_version")
            return (_HERE / "version.txt").read_text().strip()

        def synth(v=needs(tool_version), c=needs(configs), *, out: Out) -> Path:
            \"\"\"Build the netlist.\"\"\"
            record("synth", v=v)
            (out / "netlist.v").write_text(v)
            return out / "netlist.v"
    """

    def _setup(self, project):
        project.zestfile(self.ZESTFILE)
        project.write("config.toml", "x = 1\n")
        project.write("version.txt", "1.0\n")

    @pytest.mark.parametrize("args", [[], ["--list"]], ids=["zest", "zest --list"])
    def test_not_in_task_list(self, project, args):
        """ "@hidden" - hidden tasks "aren't shown in the task list"."""
        self._setup(project)
        r = project.zest(*args)
        assert r.ok, r
        assert "synth" in r.out
        assert "tool_version" not in r.out

    def test_listed_with_all(self, project):
        """ "@hidden" - "`zest --list --all` shows them too." """
        self._setup(project)
        r = project.zest("--list", "--all")
        assert r.ok, r
        assert "synth" in r.out
        assert "tool_version" in r.out

    def test_static_source_hidden_too(self, project):
        """ "Tasks marked `@hidden`, which includes all sources" - static sources as well, listed under
        "the name they're assigned to"."""
        self._setup(project)
        listed = project.zest("--list")
        everything = project.zest("--list", "--all")
        assert listed.ok, listed
        assert everything.ok, everything
        assert "configs" not in listed.out
        assert "configs" in everything.out

    def test_can_still_be_run_and_is_evaluated_every_time(self, project):
        """ "@hidden" tasks "can still be run"; "@always": "the source is evaluated every time"."""
        self._setup(project)
        assert project.zest("tool_version").ok
        r = project.zest("tool_version")
        assert r.ok, r
        assert project.count("tool_version") == 2

    def test_dependants_rerun_only_when_result_changes(self, project):
        """ "the source is evaluated every time, but the tasks that depend on it only rerun when its
        result changes." """
        self._setup(project)
        assert project.zest("synth").ok
        assert project.zest("synth").ok
        assert (project.count("tool_version"), project.count("synth")) == (2, 1)
        project.write("version.txt", "2.0\n")
        r = project.zest("synth")
        assert r.ok, r
        assert (project.count("tool_version"), project.count("synth")) == (3, 2)
        assert project.events("synth")[-1]["v"] == "2.0"


# ---------------------------------------------------------------------------
# Language plugins
# ---------------------------------------------------------------------------


def test_language_plugin_provides_sources_and_helpers(project):
    """ "Language plugins are ordinary Python libraries that provide sources and helpers." """
    project.write(
        "vendor/zest_demo_lang.py",
        """
        from zest import source, sh
        from zest_testing import record

        @source
        def compiler_version() -> str:
            record("plugin.compiler_version")
            return sh("fake-tool version", quiet=True).out.strip()

        def lang_flags(*names: str) -> list[str]:
            return [f"--{n}" for n in names]
    """,
    )
    project.zestfile("""
        from pathlib import Path
        from zest import needs, sh, Out
        from zest_testing import record
        from zest_demo_lang import compiler_version, lang_flags

        def build(version=needs(compiler_version), *, out: Out) -> Path:
            record("build", version=version)
            sh(t"fake-tool argv {lang_flags('fast', 'safe')}", cwd=out)
            (out / "version.txt").write_text(version)
            return out / "version.txt"
    """)
    pythonpath = f"{project.path('vendor')}{os.pathsep}{project.env['PYTHONPATH']}"

    r = project.zest("build", env={"PYTHONPATH": pythonpath, "FAKE_TOOL_VERSION": "1.0"})
    assert r.ok, r
    assert project.events("build")[0]["version"] == "fake-tool 1.0"
    assert [e["args"] for e in project.events("fake-tool") if e["command"] == "argv"] == [["--fast", "--safe"]]

    # The plugin's source behaves like any other source: evaluated every time, and its
    # dependants rerun only when its result changes.
    assert project.zest("build", env={"PYTHONPATH": pythonpath, "FAKE_TOOL_VERSION": "1.0"}).ok
    assert project.count("build") == 1
    r = project.zest("build", env={"PYTHONPATH": pythonpath, "FAKE_TOOL_VERSION": "2.0"})
    assert r.ok, r
    assert project.count("build") == 2
    assert project.count("plugin.compiler_version") == 3

    # A helper imported from a library isn't a task.
    listing = project.zest("--list", "--all", env={"PYTHONPATH": pythonpath})
    assert listing.ok, listing
    assert "lang_flags" not in listing.out
    # Nor is the plugin's imported source: it doesn't belong to this Zestfile.
    assert "build" in listing.out, "the listing must have been shown"
    assert "compiler_version" not in listing.out
    assert not project.zest("compiler_version", env={"PYTHONPATH": pythonpath}).ok


class TestOwnership:
    """ "Sources and tasks belong to the Zestfile that creates them, under the name they're assigned to.
    That covers the functions it defines, and the ones made by calls such as `source(...)`,
    `include(...)` or a plugin's `rtl = sv_sources(top="soc")`. A source or task that is only imported
    from a module doesn't belong to the Zestfile, so it isn't listed and can't be run by name, but it
    can still be used in `needs(...)`." """

    def _plugin(self, project):
        project.write(
            "vendor/zest_demo_rtl.py",
            """
            from zest import source
            from zest_testing import record

            def sv_sources(top: str):
                @source
                def _files() -> list[str]:
                    record("sv_sources", top=top)
                    return [f"{top}.sv"]
                return _files

            @source
            def imported_source() -> str:
                record("imported_source")
                return "imported"
        """,
        )
        return f"{project.path('vendor')}{os.pathsep}{project.env['PYTHONPATH']}"

    def test_source_made_by_a_plugin_call_is_listed_under_its_name(self, project):
        pythonpath = self._plugin(project)
        project.zestfile("""
            from zest_demo_rtl import sv_sources

            rtl = sv_sources(top="soc")

            def build():
                \"\"\"A task.\"\"\"
        """)
        r = project.zest("--list", "--all", env={"PYTHONPATH": pythonpath})
        assert r.ok, r
        assert "build" in r.out
        assert "rtl" in r.out

    def test_source_made_by_a_plugin_call_can_be_run_by_name(self, project):
        pythonpath = self._plugin(project)
        project.zestfile("""
            from zest_demo_rtl import sv_sources

            rtl = sv_sources(top="soc")
        """)
        r = project.zest("rtl", env={"PYTHONPATH": pythonpath})
        assert r.ok, r
        assert project.events("sv_sources")[0]["top"] == "soc"

    def test_imported_source_is_not_listed_or_runnable_but_can_be_needed(self, project):
        pythonpath = self._plugin(project)
        project.zestfile("""
            from zest import needs
            from zest_demo_rtl import imported_source
            from zest_testing import record

            def use(v=needs(imported_source)):
                \"\"\"Uses an imported source.\"\"\"
                record("use", v=v)
        """)
        listing = project.zest("--list", "--all", env={"PYTHONPATH": pythonpath})
        assert listing.ok, listing
        assert "use" in listing.out and "imported_source" not in listing.out
        assert not project.zest("imported_source", env={"PYTHONPATH": pythonpath}).ok
        assert project.count("imported_source") == 0
        r = project.zest("use", env={"PYTHONPATH": pythonpath})
        assert r.ok, r
        assert project.events("use")[0]["v"] == "imported"


# ---------------------------------------------------------------------------
# The top level of a Zestfile
# ---------------------------------------------------------------------------


class TestTopLevelRunsOnEveryInvocation:
    """ "It runs on every `zest` invocation, including listing tasks and tab completion." """

    ZESTFILE = """
        from zest_testing import record

        record("toplevel")

        def hello():
            \"\"\"Say hello.\"\"\"
            record("hello")
            print("hello")
    """

    @pytest.mark.parametrize(
        "args",
        [[], ["--list"], ["--list", "--all"], ["hello"], ["hello", "--help"], ["hello", "--plan"]],
        ids=["zest", "list", "list-all", "run", "help", "plan"],
    )
    def test_runs_for_invocation(self, project, args):
        project.zestfile(self.ZESTFILE)
        r = project.zest(*args)
        assert r.ok, r
        assert project.count("toplevel") >= 1

    def test_runs_during_tab_completion(self, project):
        project.zestfile(self.ZESTFILE)
        c = _tab_complete(project, "zest ")
        assert c.returncode == 0, c
        assert "hello" in c.stdout.split(), c
        assert project.count("toplevel") >= 1


class TestSourceOnlyEvaluatedWhenNeeded:
    """ "Put anything expensive, such as globbing a large tree or running a command, inside a source,
    which is only evaluated when it is needed." """

    ZESTFILE = """
        from zest import needs, source
        from zest_testing import record

        @source
        def expensive() -> list[str]:
            record("expensive")
            return ["x"]

        def uses_it(v=needs(expensive)):
            \"\"\"Needs the source.\"\"\"
            record("uses_it", v=v)

        def unrelated():
            \"\"\"Doesn't need the source.\"\"\"
            record("unrelated")
    """

    @pytest.mark.parametrize("args", [[], ["--list"], ["--list", "--all"]], ids=["zest", "list", "list-all"])
    def test_not_evaluated_when_listing_tasks(self, project, args):
        project.zestfile(self.ZESTFILE)
        r = project.zest(*args)
        assert r.ok, r
        assert "uses_it" in r.out and "unrelated" in r.out, "the task list must have been shown"
        assert project.count("expensive") == 0

    def test_not_evaluated_for_a_task_that_does_not_need_it(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("unrelated")
        assert r.ok, r
        assert project.count("unrelated") == 1
        assert project.count("expensive") == 0

    def test_not_evaluated_during_tab_completion(self, project):
        project.zestfile(self.ZESTFILE)
        c = _tab_complete(project, "zest ")
        assert c.returncode == 0, c
        assert "uses_it" in c.stdout.split(), c
        assert project.count("expensive") == 0

    def test_evaluated_when_a_requested_task_needs_it(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("uses_it")
        assert r.ok, r
        assert project.count("expensive") == 1
        assert project.events("uses_it")[0]["v"] == ["x"]
