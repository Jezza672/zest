"""Integration tests for docs/Zestfiles.md, section `# Outputs`: `## Output directories` (including
templates and `Scratch`) and `## Rules for outputs`.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import os
import re
import shutil
import stat
import textwrap
from pathlib import Path


def _same(a, b) -> bool:
    return Path(a).resolve() == Path(b).resolve()


def _inside(path, directory) -> bool:
    return Path(path).resolve().is_relative_to(Path(directory).resolve())


def _wipe_outputs(project, base=".") -> None:
    """Delete every task output directory, as `rm -rf zest-out` would."""
    shutil.rmtree(project.path(base) / "zest-out")


# ---------------------------------------------------------------------------
# Output directories
# ---------------------------------------------------------------------------


class TestOutputDirectory:
    """ "A task that produces files should take an `out: Out` parameter. Zest gives the task a
    directory next to the Zestfile, `zest-out/<task>/<hash>/`, for example `zest-out/synth/3f2a9c1e07bd/`."
    """

    def test_task_receives_a_directory_it_can_write_to(self, project):
        project.zestfile("""
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def build(*, out: Out) -> Path:
                record("build", out=str(out), is_dir=out.is_dir())
                (out / "hello.txt").write_text("hi\\n")
                return out / "hello.txt"
        """)
        r = project.zest("build")
        assert r.ok, r
        (event,) = project.events("build")
        assert event["is_dir"]
        assert (Path(event["out"]) / "hello.txt").read_text() == "hi\n"

    def test_directory_is_next_to_the_zestfile(self, project):
        """ "Zest gives the task a directory next to the Zestfile" - wherever zest is run from."""
        project.zestfile(
            """
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def build(*, out: Out) -> Path:
                record("build", out=str(out))
                (out / "hello.txt").write_text("hi\\n")
                return out / "hello.txt"
        """,
            dir="hw",
        )
        project.path("hw/sub").mkdir()
        r = project.zest("build", cwd="hw/sub")
        assert r.ok, r
        (event,) = project.events("build")
        assert _inside(event["out"], project.path("hw/zest-out"))
        assert not project.path("hw/sub/zest-out").exists()

    def test_directory_is_zest_out_task_and_a_12_character_hash(self, project):
        """ "`zest-out/<task>/<hash>/`, for example `zest-out/synth/3f2a9c1e07bd/`. The 12-character hash
        is made from every parameter value the task receives" """
        project.zestfile("""
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def synth(top: str = "soc", width: int = 32, *, out: Out) -> Path:
                record("synth", out=str(out))
                (out / "netlist.v").write_text(f"{top} {width}\\n")
                return out / "netlist.v"
        """)
        r = project.zest("synth")
        assert r.ok, r
        (event,) = project.events("synth")
        out = Path(event["out"]).resolve()
        assert out.parent == project.path("zest-out/synth").resolve()
        assert re.fullmatch(r"[0-9a-f]{12}", out.name), out.name

    def test_name_has_no_parameter_names_or_values(self, project):
        """The directory name is a hash, not `name=value` names."""
        project.zestfile("""
            from pathlib import Path
            from zest import Out

            def synth(top: str = "soc", width: int = 32, *, out: Out) -> Path:
                return out / "netlist.v"
        """)
        name = project.out_dir("synth", "top=alu", "width=16").name
        assert not any(bit in name for bit in ("top", "width", "alu", "=", ","))

    def test_doc_example_runs_its_tool_in_the_directory(self, project):
        """The `synth` example: "sh(t"synth-tool --top {top} --width {width} --recipe {recipe} {srcs}",
        cwd=out)" and "return out / "netlist.v""."""
        project.zestfile("""
            from pathlib import Path
            from zest import needs, source, sh, Out
            from zest_testing import record

            _HERE = Path(__file__).parent

            @source
            def tool_version() -> str:
                return sh("fake-tool version", quiet=True).out

            @source
            def design_files(top: str) -> list[Path]:
                return sorted((_HERE / "rtl").glob(f"{top}*.sv"))

            @needs(tool_version)
            def synth(top: str, width: int = 32, srcs=needs(design_files),
                      recipe: Path = Path("flows/synth.cfg"), *, out: Out) -> Path:
                \"\"\"Synthesise `top`.\"\"\"
                record("synth", out=str(out))
                sh(t"fake-tool argv --top {top} --width {width} --recipe {recipe} {srcs}", cwd=out)
                sh(t"fake-tool write netlist.v {top}", cwd=out)
                return out / "netlist.v"

            def report(netlist=needs(synth)):
                record("report", netlist=str(netlist), text=netlist.read_text())
        """)
        project.write("rtl/soc.sv", "module soc;\n")
        project.write("flows/synth.cfg", "effort high\n")
        r = project.zest("report", "top=soc")
        assert r.ok, r
        out = Path(project.events("synth")[0]["out"])
        tool_runs = [e for e in project.events("fake-tool") if e["command"] in ("argv", "write")]
        assert tool_runs and all(_same(e["cwd"], out) for e in tool_runs)
        argv = next(e["args"] for e in tool_runs if e["command"] == "argv")
        assert argv[:4] == ["--top", "soc", "--width", "32"]
        (report,) = project.events("report")
        assert _same(report["netlist"], out / "netlist.v")
        assert report["text"] == "soc"


class TestDirectoryIsUnique:
    """ "The 12-character hash is made from every parameter value the task receives, including the
    values it passes on to its dependencies. ... So each parameterisation of a task always has the same
    directory, and many of them can exist side by side." """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, Out
        from zest_testing import record

        def synth(top: str = "soc", width: int = 32, *, out: Out) -> Path:
            record("synth", top=top, width=width, out=str(out))
            (out / "netlist.v").write_text(f"{top} {width}\\n")
            return out / "netlist.v"

        def lint(top: str = "soc", width: int = 32, *, out: Out) -> Path:
            record("lint", out=str(out))
            (out / "lint.rpt").write_text("clean\\n")
            return out / "lint.rpt"

        def pkg(netlist=needs(synth), *, out: Out) -> Path:
            record("pkg", out=str(out))
            (out / "pkg.txt").write_text(netlist.read_text())
            return out / "pkg.txt"
    """

    def test_different_tasks_with_the_same_values(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.out_dir("synth", "top=soc") != project.out_dir("lint", "top=soc")

    def test_every_parameter_value(self, project):
        project.zestfile(self.ZESTFILE)
        dirs = {
            project.out_dir("synth"),
            project.out_dir("synth", "width=8"),
            project.out_dir("synth", "width=16"),
            project.out_dir("synth", "top=alu"),
            project.out_dir("synth", "top=alu", "width=8"),
        }
        assert len(dirs) == 5

    def test_same_values_same_directory(self, project):
        project.zestfile(self.ZESTFILE)
        first = project.out_dir("synth", "width=8")
        assert _inside(first, project.path("zest-out/synth"))
        assert first == project.out_dir("synth", "width=8")

    def test_values_passed_on_to_dependencies(self, project):
        """ "including the values it passes on to its dependencies" """
        project.zestfile(self.ZESTFILE)
        assert project.out_dir("pkg", "top=alu") != project.out_dir("pkg", "top=cpu")
        assert project.out_dir("pkg", "width=8") != project.out_dir("pkg", "width=16")
        assert project.zest("pkg", "top=alu").ok
        assert project.zest("pkg", "top=cpu").ok
        assert (project.out_dir("pkg", "top=alu") / "pkg.txt").read_text() == "alu 32\n"
        assert (project.out_dir("pkg", "top=cpu") / "pkg.txt").read_text() == "cpu 32\n"

    def test_path_parameter_counts_by_its_path_not_its_content(self, project):
        """ "a `Path` parameter counts by its path, not its content" """
        project.zestfile("""
            from pathlib import Path
            from zest import Out

            def build(cfg: Path = Path("cfg.txt"), *, out: Out) -> Path:
                return out / "result.txt"
        """)
        project.write("cfg.txt", "one\n")
        project.write("other.txt", "one\n")
        before = project.out_dir("build")
        project.write("cfg.txt", "two\n")
        assert project.out_dir("build") == before
        assert project.out_dir("build", "cfg=other.txt") != before


class TestUnkeyedNotPartOfName:
    """ "`Unkeyed` parameters aren't included" in the hash." """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, Out, Unkeyed
        from zest_testing import record

        def build(top: str = "soc", jobs: Unkeyed[int] = 8, *, out: Out) -> Path:
            record("build", jobs=jobs, out=str(out))
            (out / "result.txt").write_text(top)
            return out / "result.txt"

        def pkg(result=needs(build), *, out: Out) -> Path:
            record("pkg", out=str(out))
            (out / "pkg.txt").write_text(result.read_text())
            return out / "pkg.txt"
    """

    def test_own_unkeyed_parameter(self, project):
        project.zestfile(self.ZESTFILE)
        two = project.out_dir("build", "jobs=2")
        assert _inside(two, project.path("zest-out/build"))
        sixteen = project.out_dir("build", "jobs=16")
        assert two == sixteen
        assert "jobs" not in str(two)
        assert project.out_dir("build", "top=alu") != two

    def test_dependency_unkeyed_parameter(self, project):
        project.zestfile(self.ZESTFILE)
        two = project.out_dir("pkg", "jobs=2")
        assert _inside(two, project.path("zest-out/pkg"))
        assert two == project.out_dir("pkg", "jobs=16")
        assert "jobs" not in str(two)
        assert project.out_dir("pkg", "top=alu") != two

    def test_task_receives_unkeyed_value_in_the_same_directory(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("build", "jobs=3").ok
        (event,) = project.events("build")
        assert event["jobs"] == 3
        assert _same(event["out"], project.out_dir("build", "jobs=5"))


class TestRestoredAsAUnit:
    """ "Everything written into `out` is the task's output, and it is cached and restored as a unit:
    file contents, permissions, symlinks and the task's log." """

    ZESTFILE = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def bundle(*, out: Out) -> Path:
            record("bundle")
            print("bundle-log-marker")
            (out / "data.txt").write_text("payload\\n")
            (out / "nested" / "deeper").mkdir(parents=True, exist_ok=True)
            (out / "nested" / "deeper" / "file.txt").write_text("deep\\n")
            script = out / "run.sh"
            script.write_text("#!/bin/sh\\necho hi\\n")
            script.chmod(0o755)
            secret = out / "secret.txt"
            secret.write_text("secret\\n")
            secret.chmod(0o600)
            for name, target in (("link.txt", "data.txt"), ("deeper_link", "nested/deeper")):
                (out / name).unlink(missing_ok=True)
                (out / name).symlink_to(target)
            return out / "data.txt"
    """

    def _run_wipe_and_restore(self, project) -> Path:
        project.zestfile(self.ZESTFILE)
        first = project.zest("bundle")
        assert first.ok, first
        _wipe_outputs(project)
        again = project.zest("bundle")
        assert again.ok, again
        assert project.count("bundle") == 1, "the task should have been restored, not run"
        return project.out_dir("bundle")

    def test_file_contents(self, project):
        out = self._run_wipe_and_restore(project)
        assert (out / "data.txt").read_text() == "payload\n"
        assert (out / "nested" / "deeper" / "file.txt").read_text() == "deep\n"
        assert (out / "run.sh").read_text() == "#!/bin/sh\necho hi\n"

    def test_permissions(self, project):
        out = self._run_wipe_and_restore(project)
        assert stat.S_IMODE((out / "run.sh").stat().st_mode) == 0o755
        assert stat.S_IMODE((out / "secret.txt").stat().st_mode) == 0o600

    def test_symlinks(self, project):
        out = self._run_wipe_and_restore(project)
        assert (out / "link.txt").is_symlink()
        assert os.readlink(out / "link.txt") == "data.txt"
        assert (out / "deeper_link").is_symlink()
        assert os.readlink(out / "deeper_link") == "nested/deeper"
        assert (out / "deeper_link" / "file.txt").read_text() == "deep\n"

    def test_log(self, project):
        self._run_wipe_and_restore(project)
        log = project.zest("bundle", "--log")
        assert log.ok, log
        assert "bundle-log-marker" in log.out

    def test_one_missing_file_is_restored(self, project):
        """ "restored as a unit" - a file deleted from the directory comes back with the rest."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("bundle").ok
        out = project.out_dir("bundle")
        (out / "nested" / "deeper" / "file.txt").unlink()
        r = project.zest("bundle")
        assert r.ok, r
        assert project.count("bundle") == 1
        assert (out / "nested" / "deeper" / "file.txt").read_text() == "deep\n"
        assert (out / "data.txt").read_text() == "payload\n"

    def test_return_value_restored_with_the_directory(self, project):
        """ "cached and restored as a unit" - the returned path points into the restored directory."""
        base = textwrap.dedent(self.ZESTFILE).replace("from zest import Out", "from zest import needs, Out")
        project.zestfile(
            base
            + textwrap.dedent("""
            def show(data=needs(bundle)):
                record("show", path=str(data), text=data.read_text())
        """)
        )
        assert project.zest("show").ok
        _wipe_outputs(project)
        r = project.zest("show")
        assert r.ok, r
        assert project.count("bundle") == 1
        first, second = project.events("show")
        assert second["path"] == first["path"]
        assert second["text"] == "payload\n"


class TestParameterisationsSideBySide:
    """ "Because the directory depends on the parameter values, different parameterisations never
    overwrite each other and many of them can exist side by side." """

    ZESTFILE = """
        from pathlib import Path
        from zest import needs, each, Out
        from zest_testing import record

        def synth(width: int = 32, *, out: Out) -> Path:
            record("synth", width=width)
            (out / "netlist.v").write_text(f"width {width}\\n")
            return out / "netlist.v"

        def sweep(netlists=needs(synth, width=each([8, 16, 32]))):
            record("sweep", paths=[str(p) for p in netlists.values()])
    """

    def test_runs_one_after_another_coexist(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth", "width=8").ok
        assert project.zest("synth", "width=16").ok
        d8, d16 = project.out_dir("synth", "width=8"), project.out_dir("synth", "width=16")
        assert (d8 / "netlist.v").read_text() == "width 8\n"
        assert (d16 / "netlist.v").read_text() == "width 16\n"
        r = project.zest("synth", "width=8")
        assert r.ok, r
        assert project.count("synth") == 2
        assert (d8 / "netlist.v").read_text() == "width 8\n"
        assert (d16 / "netlist.v").read_text() == "width 16\n"

    def test_fan_out_points_coexist(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("sweep")
        assert r.ok, r
        assert project.count("synth") == 3
        (event,) = project.events("sweep")
        paths = [Path(p) for p in event["paths"]]
        assert len({p.parent.resolve() for p in paths}) == 3
        assert [p.read_text() for p in paths] == ["width 8\n", "width 16\n", "width 32\n"]


class TestWhere:
    """ "`zest synth width=16 --where` prints the directory." """

    ZESTFILE = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def synth(top: str = "soc", width: int = 32, *, out: Out) -> Path:
            record("synth", out=str(out))
            (out / "netlist.v").write_text(f"{top} {width}\\n")
            return out / "netlist.v"
    """

    def test_prints_the_directory_the_task_writes_to(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth", "width=16").ok
        (event,) = project.events("synth")
        r = project.zest("synth", "width=16", "--where")
        assert r.ok, r
        assert _same(r.out.strip(), event["out"])
        assert (Path(r.out.strip()) / "netlist.v").read_text() == "soc 16\n"

    def test_does_not_run_the_task(self, project):
        # ASSUMPTION: `--where` only prints the path; it doesn't run (or restore) the task, so it
        # works before the task has ever run.
        project.zestfile(self.ZESTFILE)
        r = project.zest("synth", "width=16", "--where")
        assert r.ok, r
        assert project.count("synth") == 0
        where = Path(r.out.strip())
        assert where.is_absolute()
        assert _inside(where, project.path("zest-out"))

    def test_what_shows_the_task_and_values_that_produced_a_file(self, project):
        """ "`zest --what <path>` goes the other way: given a file or directory, it shows the task and
        parameter values that produced it, and the command that rebuilds it." """
        project.zestfile(self.ZESTFILE)
        assert project.zest("synth", "top=alu", "width=16").ok
        out = project.out_dir("synth", "top=alu", "width=16")
        for target in (out / "netlist.v", out):
            r = project.zest("--what", str(target))
            assert r.ok, r
            assert "synth" in r.output and "alu" in r.output and "16" in r.output, r
            # ASSUMPTION: the rebuild command is shown as `zest synth ...` with the values.
            assert "zest synth" in r.output, r
        assert project.count("synth") == 1, "--what doesn't run anything"


class TestEmptiedBeforeTheRun:
    """ "Zest empties `out` before the task runs, so nothing from an earlier run is left in it, and a
    restore makes `out` match the cached outputs exactly." """

    def test_out_is_empty_when_the_task_starts(self, project):
        project.zestfile("""
            import os
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def build(*, out: Out) -> Path:
                record("build", before=sorted(os.listdir(out)))
                (out / f"file{len(os.listdir(out))}.txt").write_text("x")
                (out / "stale.txt").write_text("x")
                return out / "stale.txt"
        """)
        assert project.zest("build").ok
        r = project.zest("build", "--rerun")
        assert r.ok, r
        assert [e["before"] for e in project.events("build")] == [[], []]
        assert sorted(p.name for p in project.out_dir("build").iterdir()) == ["file0.txt", "stale.txt"]

    def test_a_restore_matches_the_cached_outputs_exactly(self, project):
        """Two runs share a directory; restoring the first removes the second's extra file."""
        project.zestfile(TEMPLATE_SHARED)
        assert project.zest("sim", "seed=1", "config=a").ok
        shared = project.out_dir("sim", "seed=1", "config=a")
        assert project.zest("sim", "seed=1", "config=b").ok
        assert sorted(p.name for p in shared.iterdir()) == ["only_b.txt", "result.txt"]
        r = project.zest("sim", "seed=1", "config=a")
        assert r.ok, r
        assert project.count("sim") == 2, "the first run was restored, not rerun"
        assert sorted(p.name for p in shared.iterdir()) == ["result.txt"]
        assert (shared / "result.txt").read_text() == "a"


TEMPLATE_SHARED = """
    from pathlib import Path
    from zest import Out
    from zest_testing import record

    def sim(seed: int, config: str, *, out: Out = ".build/sim/seed_{seed}/") -> Path:
        record("sim", seed=seed, config=config, out=str(out))
        (out / "result.txt").write_text(config)
        if config == "b":
            (out / "only_b.txt").write_text("b")
        return out / "result.txt"
"""


class TestHashClash:
    """Two sets of values that share one output location are reported, with a warning that names the location
    (wiki Architecture §6)."""

    ZESTFILE = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def sim(a: str, b: str, *, out: Out = ".build/sim/{a}{b}/") -> Path:
            record("sim", a=a, b=b)
            (out / "result.txt").write_text(a + b)
            return out / "result.txt"
    """

    def test_other_values_at_the_same_location_warn_once(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("sim", "a=1", "b=23").ok
        r = project.zest("sim", "a=12", "b=3")
        assert r.ok, r
        warnings = [line for line in r.output.splitlines() if line.startswith("warning:")]
        assert len(warnings) == 1, r
        assert "hash clash" in warnings[0] and ".build/sim/123" in warnings[0]

    def test_the_same_values_again_don_t_warn(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("sim", "a=1", "b=23").ok
        r = project.zest("sim", "a=1", "b=23")
        assert r.ok, r
        assert "warning:" not in r.output

    def test_values_the_template_doesnt_depend_on_are_not_a_clash(self, project):
        project.zestfile(TEMPLATE_SHARED)
        assert project.zest("sim", "seed=1", "config=a").ok
        r = project.zest("sim", "seed=1", "config=b")
        assert r.ok, r
        assert "hash clash" not in r.output


class TestTemplates:
    """ "A task can choose its own directory with a template. The template is relative to the Zestfile,
    and can use any parameter value the task receives: `out: Out = ".build/sim/seed_{seed}/{hash}/"`." """

    ZESTFILE = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def sim(seed: int, config: str = "small", *, out: Out = ".build/sim/seed_{seed}/{hash}/") -> Path:
            record("sim", seed=seed, config=config, out=str(out))
            (out / "result.txt").write_text(f"{seed} {config}")
            return out / "result.txt"
    """

    def test_directory_follows_the_template(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("sim", "seed=3").ok
        (event,) = project.events("sim")
        out = Path(event["out"]).resolve()
        assert out.parent == project.path(".build/sim/seed_3").resolve()
        assert re.fullmatch(r"[0-9a-f]{12}", out.name), out.name

    def test_changing_the_template_reruns_the_task(self, project):
        """ "Outputs can contain absolute paths" (Cache location): a result made at another place isn't
        restored, so a task whose template changed runs again, though its code and values didn't."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("sim", "seed=3").ok
        assert project.count("sim") == 1
        project.zestfile(self.ZESTFILE.replace(".build/sim", ".build/other"))
        r = project.zest("sim", "seed=3")
        assert r.ok, r
        assert project.count("sim") == 2
        assert project.events("sim")[-1]["out"].count(".build/other") == 1

    def test_template_is_relative_to_the_zestfile(self, project):
        project.zestfile(self.ZESTFILE, dir="hw")
        project.path("hw/sub").mkdir()
        assert project.zest("sim", "seed=3", cwd="hw/sub").ok
        (event,) = project.events("sim")
        assert _inside(event["out"], project.path("hw/.build/sim/seed_3"))

    def test_hash_stands_for_the_values_the_template_does_not_name(self, project):
        """ "`{hash}` stands for the parameter values the template doesn't name; here, `config` and
        anything passed on to dependencies." """
        project.zestfile(self.ZESTFILE)
        a = project.out_dir("sim", "seed=3", "config=a")
        assert a == project.out_dir("sim", "seed=3", "config=a")
        assert a != project.out_dir("sim", "seed=3", "config=b")
        assert _inside(a, project.path(".build/sim/seed_3"))
        assert _inside(project.out_dir("sim", "seed=4", "config=a"), project.path(".build/sim/seed_4"))

    def test_values_passed_on_to_dependencies_are_in_the_hash(self, project):
        project.zestfile(
            self.ZESTFILE
            + """
        from zest import needs

        def top(s=needs(sim, seed=3), *, out: Out = ".build/top/{hash}/") -> Path:
            return out / "x"
"""
        )
        assert project.out_dir("top", "config=a") != project.out_dir("top", "config=b")

    def test_left_out_values_share_the_directory_and_replace_each_other(self, project):
        """ "If a template leaves some values out, parameterisations that differ only in those share
        the directory and replace each other's outputs. Zest restores whichever one is needed." """
        project.zestfile(TEMPLATE_SHARED)
        assert project.zest("sim", "seed=1", "config=a").ok
        assert project.zest("sim", "seed=1", "config=b").ok
        shared = project.out_dir("sim", "seed=1", "config=a")
        assert shared == project.out_dir("sim", "seed=1", "config=b")
        assert (shared / "result.txt").read_text() == "b"
        r = project.zest("sim", "seed=1", "config=a")
        assert r.ok, r
        assert project.count("sim") == 2
        assert (shared / "result.txt").read_text() == "a"
        r = project.zest("sim", "seed=1", "config=b")
        assert r.ok, r
        assert project.count("sim") == 2, "each is cached on its own"
        assert (shared / "result.txt").read_text() == "b"
        assert (shared / "only_b.txt").read_text() == "b"

    def test_two_runs_in_one_invocation_with_the_same_directory_is_an_error(self, project):
        """ "Two runs in one invocation that would use the same directory are an error." """
        project.zestfile(
            TEMPLATE_SHARED
            + """
    from zest import needs, each

    def both(runs=needs(sim, config=each(["a", "b"]))):
        record("both")
"""
        )
        r = project.zest("both", "seed=1")
        assert not r.ok, r
        assert project.count("sim") == 0 and project.count("both") == 0
        assert os.path.join(".build", "sim", "seed_1") in r.output, r


class TestOutputDirSetting:
    """ "The `output-dir` setting moves `zest-out`. Templates aren't affected by it." and, from the
    settings table: "Where default output directories go. A relative path is resolved next to each
    Zestfile. An absolute path gets each Zestfile's path within the project added beneath it." """

    ZESTFILE = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def build(*, out: Out) -> Path:
            record("build", out=str(out))
            (out / "r.txt").write_text("r")
            return out / "r.txt"

        def tmpl(*, out: Out = ".build/tmpl/") -> Path:
            record("tmpl", out=str(out))
            (out / "r.txt").write_text("t")
            return out / "r.txt"
    """

    def test_relative_path_is_resolved_next_to_the_zestfile(self, project):
        project.zestfile(self.ZESTFILE, dir="hw")
        project.write("pyproject.toml", "[project]\nname = 'p'\n\n[tool.zest]\noutput-dir = 'artefacts'\n")
        assert project.zest("build", cwd="hw").ok
        (event,) = project.events("build")
        assert _inside(event["out"], project.path("hw/artefacts/build"))
        assert not project.path("hw/zest-out").exists()

    def test_environment_variable_sets_it(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("build", env={"ZEST_OUTPUT_DIR": "elsewhere"})
        assert r.ok, r
        (event,) = project.events("build")
        assert _inside(event["out"], project.path("elsewhere/build"))

    def test_absolute_path_gets_the_zestfiles_path_added_beneath_it(self, project, tmp_path):
        project.write("pyproject.toml", "[project]\nname = 'p'\n")
        project.zestfile(self.ZESTFILE, dir="hw")
        elsewhere = tmp_path / "elsewhere"
        r = project.zest("build", cwd="hw", env={"ZEST_OUTPUT_DIR": str(elsewhere)})
        assert r.ok, r
        (event,) = project.events("build")
        assert _inside(event["out"], elsewhere / "hw")
        assert _inside(event["out"], elsewhere / "hw" / "build")

    def test_templates_are_not_affected(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("tmpl", env={"ZEST_OUTPUT_DIR": "elsewhere"})
        assert r.ok, r
        (event,) = project.events("tmpl")
        assert _inside(event["out"], project.path(".build/tmpl"))
        assert not project.path("elsewhere").exists()


class TestScratch:
    """ "Some tools leave scratch files in their working directory. Give those tasks a `Scratch`
    directory instead: `def run(*, tmp: Scratch): sh("some-tool", cwd=tmp)`. A `Scratch` directory isn't
    cached. Each run gets a fresh, empty one in the temp directory of the machine running the task. It
    is deleted when the task succeeds and kept when it fails, and the failure message gives its path.
    The `scratch-dir` setting moves it." """

    RUN = """
        import os
        from zest import sh, Scratch, TaskFailed
        from zest_testing import record

        def run(fail: bool = False, *, tmp: Scratch):
            record("run", tmp=str(tmp), is_dir=tmp.is_dir(), before=sorted(os.listdir(tmp)))
            sh("fake-tool write junk.tmp scratch", cwd=tmp)
            if fail:
                raise TaskFailed("the-run-failed")
    """

    def test_gives_the_tool_a_working_directory(self, project):
        project.zestfile(self.RUN)
        r = project.zest("run")
        assert r.ok, r
        (event,) = project.events("run")
        assert event["is_dir"]
        (tool,) = project.events("fake-tool")
        assert _same(tool["cwd"], event["tmp"])

    def test_task_with_only_scratch_runs_every_time(self, project):
        """ "A `Scratch` directory isn't cached." """
        # ASSUMPTION: a Scratch directory isn't an output, so a task with only `Scratch` produces
        # nothing and (per "Which tasks are cached") runs every time.
        project.zestfile(self.RUN)
        assert project.zest("run").ok
        r = project.zest("run")
        assert r.ok, r
        assert project.count("run") == 2

    def test_scratch_files_are_not_restored(self, project):
        """ "A `Scratch` directory isn't cached": restoring the task brings back `out`, not the scratch files."""
        project.zestfile("""
            from pathlib import Path
            from zest import sh, Out, Scratch
            from zest_testing import record

            def build(*, out: Out, tmp: Scratch) -> Path:
                record("build", out=str(out), tmp=str(tmp))
                sh("fake-tool write junk.tmp scratch", cwd=tmp)
                (out / "result.txt").write_text("result\\n")
                return out / "result.txt"
        """)
        assert project.zest("build").ok
        (event,) = project.events("build")
        out, tmp = Path(event["out"]), Path(event["tmp"])
        assert not _inside(tmp, out), "scratch files would be cached if they were inside `out`"
        _wipe_outputs(project)
        shutil.rmtree(tmp, ignore_errors=True)

        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 1
        assert (out / "result.txt").read_text() == "result\n"
        assert not (tmp / "junk.tmp").exists()
        assert list(out.rglob("junk.tmp")) == []

    def test_each_run_gets_a_fresh_empty_directory(self, project):
        project.zestfile(self.RUN)
        assert project.zest("run").ok
        assert project.zest("run").ok
        assert [e["before"] for e in project.events("run")] == [[], []]

    def test_is_in_the_temp_directory_of_the_machine(self, project):
        project.zestfile(self.RUN)
        tmpdir = project.path("my-tmp")
        tmpdir.mkdir()
        r = project.zest("run", env={"TMPDIR": str(tmpdir)})
        assert r.ok, r
        assert _inside(project.events("run")[0]["tmp"], tmpdir)

    def test_deleted_when_the_task_succeeds(self, project):
        project.zestfile(self.RUN)
        assert project.zest("run").ok
        (event,) = project.events("run")
        assert event["is_dir"], "it existed while the task ran"
        assert len(project.events("fake-tool")) == 1
        assert not Path(event["tmp"]).exists()

    def test_kept_when_the_task_fails_and_the_message_gives_its_path(self, project):
        project.zestfile(self.RUN)
        r = project.zest("run", "fail=true")
        assert not r.ok, r
        (event,) = project.events("run")
        tmp = Path(event["tmp"])
        assert (tmp / "junk.tmp").read_text() == "scratch"
        assert "the-run-failed" in r.output
        assert str(tmp) in r.output, r

    def test_scratch_dir_setting_moves_it(self, project, tmp_path):
        """ "The `scratch-dir` setting moves it." """
        project.zestfile(self.RUN)
        elsewhere = tmp_path / "scratch-here"
        elsewhere.mkdir()
        r = project.zest("run", env={"ZEST_SCRATCH_DIR": str(elsewhere)})
        assert r.ok, r
        assert _inside(project.events("run")[0]["tmp"], elsewhere)


# ---------------------------------------------------------------------------
# Rules for outputs
# ---------------------------------------------------------------------------


class TestOutputsDeclaredUpFront:
    """ "Outputs should be declared up front, either as parameters or as decorators, so Zest knows what
    a task produces without running it." """

    def test_help_shows_output_directory_without_running(self, project):
        # ASSUMPTION: `--help` ("where outputs go") names the task's output directory.
        project.zestfile("""
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def synth(top: str = "soc", *, out: Out) -> Path:
                \"\"\"Synthesise `top`.\"\"\"
                record("synth")
                (out / "netlist.v").write_text(top)
                return out / "netlist.v"
        """)
        r = project.zest("synth", "--help")
        assert r.ok, r
        assert "zest-out" in r.out
        assert project.count("synth") == 0

    def test_help_shows_created_path_without_running(self, project):
        # ASSUMPTION: `--help` ("where outputs go") shows a `@creates` path, either as the template or
        # filled in with the given parameter values.
        project.zestfile("""
            from zest import creates, sh
            from zest_testing import record

            @creates("src/generated/{block}_regs.svh")
            def regs(block: str):
                \"\"\"Generate register headers.\"\"\"
                record("regs")
                sh(t"fake-tool write src/generated/{block}_regs.svh {block}")
        """)
        r = project.zest("regs", "block=uart", "--help")
        assert r.ok, r
        assert "src/generated/" in r.out
        assert "_regs.svh" in r.out
        assert project.count("regs") == 0


class TestOneWriterPerFile:
    """ "Each file should have exactly one task that writes it, and each parameterisation of a task
    should write different paths. A task that wants to change another task's output should write a
    new file of its own." """

    # "Zest checks these rules before running anything." ASSUMPTION: the error names the path.

    def test_two_tasks_creating_the_same_file_is_an_error(self, project):
        project.zestfile("""
            from zest import creates, sh
            from zest_testing import record

            @creates("gen/shared.h")
            def first():
                record("first")
                sh("fake-tool write gen/shared.h first")

            @creates("gen/shared.h")
            def second():
                record("second")
                sh("fake-tool write gen/shared.h second")
        """)
        r = project.zest("first", "second")
        assert not r.ok, r
        assert "shared.h" in r.output
        assert project.count("first") == 0
        assert project.count("second") == 0

    def test_two_parameterisations_writing_the_same_path_is_an_error(self, project):
        project.zestfile("""
            from zest import creates, needs, each, sh
            from zest_testing import record

            @creates("gen/regs.h")
            def regs(block: str):
                record("regs", block=block)
                sh(t"fake-tool write gen/regs.h {block}")

            def all_regs(headers=needs(regs, block=each(["uart", "spi"]))):
                record("all_regs")
        """)
        r = project.zest("all_regs")
        assert not r.ok, r
        assert "regs.h" in r.output
        assert project.count("regs") == 0
        assert project.count("all_regs") == 0

    def test_two_tasks_with_the_same_template_directory_is_an_error(self, project):
        """ "two tasks, or two runs of one task, would write the same file or directory" """
        project.zestfile("""
            from pathlib import Path
            from zest import needs, Out
            from zest_testing import record

            def first(*, out: Out = ".build/shared/") -> Path:
                record("first")
                return out / "a"

            def second(*, out: Out = ".build/shared/") -> Path:
                record("second")
                return out / "b"
        """)
        r = project.zest("first", "second")
        assert not r.ok, r
        assert project.count("first") == 0 and project.count("second") == 0
        assert "shared" in r.output

    def test_two_modifies_tasks_over_the_same_files_is_an_error(self, project):
        """ "two `@modifies` tasks would change the same files" """
        project.zestfile("""
            from zest import modifies
            from zest_testing import record

            @modifies("rtl/*.sv")
            def fmt_a():
                record("fmt_a")

            @modifies("rtl/*.sv")
            def fmt_b():
                record("fmt_b")
        """)
        project.write("rtl/a.sv", "module a;\n")
        r = project.zest("fmt_a", "fmt_b")
        assert not r.ok, r
        assert project.count("fmt_a") == 0 and project.count("fmt_b") == 0

    READER_WRITER = """
        from pathlib import Path
        from zest import creates, needs, sh
        from zest_testing import record

        @creates("gen/regs.h")
        def writer():
            record("writer")
            sh("fake-tool write gen/regs.h generated")

        {decorator}
        def reader(header: Path = Path("gen/regs.h")):
            record("reader")
    """

    def test_reading_what_another_task_writes_without_a_dependency_is_an_error(self, project):
        """ "a task reads files that another task writes, and neither depends on the other." """
        project.zestfile(self.READER_WRITER.format(decorator=""))
        r = project.zest("reader", "writer")
        assert not r.ok, r
        assert "gen/regs.h" in r.output and "needs(writer)" in r.output, r
        assert project.count("reader") == 0 and project.count("writer") == 0

    def test_adding_a_needs_puts_them_in_order(self, project):
        """ "Add a `needs` to put them in order." """
        project.zestfile(self.READER_WRITER.format(decorator="@needs(writer)"))
        r = project.zest("reader", "writer")
        assert r.ok, r
        assert [e["name"] for e in project.events() if e["name"] in ("writer", "reader")] == ["writer", "reader"]

    def test_writing_a_new_file_of_its_own_leaves_the_original_alone(self, project):
        """ "A task that wants to change another task's output should write a new file of its own." """
        project.zestfile("""
            from pathlib import Path
            from zest import needs, Out
            from zest_testing import record

            def synth(*, out: Out) -> Path:
                record("synth")
                (out / "netlist.v").write_text("original\\n")
                return out / "netlist.v"

            def patch(netlist=needs(synth), *, out: Out) -> Path:
                record("patch")
                patched = out / "netlist_patched.v"
                patched.write_text(netlist.read_text() + "patched\\n")
                return patched
        """)
        assert project.zest("patch").ok
        r = project.zest("patch")
        assert r.ok, r
        assert (project.count("synth"), project.count("patch")) == (1, 1)
        assert (project.out_dir("synth") / "netlist.v").read_text() == "original\n"
        assert (project.out_dir("patch") / "netlist_patched.v").read_text() == "original\npatched\n"


def _asks_to_delete_or_force(r) -> bool:
    return "--force" in r.output and re.search(r"delet|remov", r.output, re.IGNORECASE) is not None


class TestRestoreNeverOverwritesYourWork:
    """ "Restoring from the cache doesn't destroy your work. Zest only replaces or removes an existing
    file if it has a copy of the file's current content, because Zest wrote it or recorded it as a
    `@modifies` *before* state. Otherwise Zest stops with an error that names the file and tells you to
    delete it or pass `--force`." """

    # `gen` is cached per content of spec.txt, and always writes to the same directory, so switching
    # spec.txt back to an earlier content makes Zest restore over what is there.
    OUT_ZESTFILE = """
        from pathlib import Path
        from zest import needs, source, Out
        from zest_testing import record

        spec = source("spec.txt")

        def gen(files=needs(spec), *, out: Out) -> Path:
            record("gen")
            text = "".join(Path(f).read_text() for f in files)
            (out / "result.txt").write_text("generated from " + text)
            return out / "result.txt"
    """

    CREATES_ZESTFILE = """
        from pathlib import Path
        from zest import creates, sh
        from zest_testing import record

        @creates("src/generated/{block}_regs.svh")
        def regs(block: str, spec: Path = Path("spec/regs.yaml")):
            record("regs", block=block)
            text = f"// {block} from {spec.read_text().strip()}"
            sh(t"fake-tool write src/generated/{block}_regs.svh {text}")
    """

    def _out_v1_v2(self, project) -> Path:
        project.zestfile(self.OUT_ZESTFILE)
        project.write("spec.txt", "v1\n")
        assert project.zest("gen").ok
        project.write("spec.txt", "v2\n")
        assert project.zest("gen").ok
        assert project.count("gen") == 2
        result = project.out_dir("gen") / "result.txt"
        assert result.read_text() == "generated from v2\n"
        return result

    def _creates_v1_v2(self, project) -> Path:
        project.zestfile(self.CREATES_ZESTFILE)
        project.write("spec/regs.yaml", "v1\n")
        assert project.zest("regs", "block=uart").ok
        project.write("spec/regs.yaml", "v2\n")
        assert project.zest("regs", "block=uart").ok
        assert project.count("regs") == 2
        header = project.path("src/generated/uart_regs.svh")
        assert header.read_text() == "// uart from v2"
        return header

    def test_overwrites_a_missing_file(self, project):
        """ "Zest only replaces or removes an existing file if it has a copy" - a missing file is simply restored."""
        result = self._out_v1_v2(project)
        result.unlink()
        r = project.zest("gen")
        assert r.ok, r
        assert project.count("gen") == 2
        assert result.read_text() == "generated from v2\n"

    def test_overwrites_content_written_by_zest(self, project):
        """ "it has a copy of the file's current content, because Zest wrote it" """
        result = self._out_v1_v2(project)
        project.write("spec.txt", "v1\n")
        r = project.zest("gen")
        assert r.ok, r
        assert project.count("gen") == 2, "the v1 result should be restored, not rebuilt"
        assert result.read_text() == "generated from v1\n"

    def test_stops_when_you_edited_an_output_file(self, project):
        """ "Otherwise Zest stops with an error that names the file and tells you to delete it or pass
        `--force`." """
        result = self._out_v1_v2(project)
        result.write_text("my hand edit\n")
        project.write("spec.txt", "v1\n")
        r = project.zest("gen")
        assert not r.ok, r
        assert "result.txt" in r.output
        assert _asks_to_delete_or_force(r), r
        assert result.read_text() == "my hand edit\n"
        assert project.count("gen") == 2

    def test_force_overwrites_an_edited_output_file(self, project):
        """ "pass `--force`" - and from Command line: "Goes ahead where Zest would otherwise stop:
        restoring from the cache may replace or remove files that Zest has no copy of, ..." """
        result = self._out_v1_v2(project)
        result.write_text("my hand edit\n")
        project.write("spec.txt", "v1\n")
        r = project.zest("gen", "--force")
        assert r.ok, r
        assert result.read_text() == "generated from v1\n"
        assert project.count("gen") == 2

    def test_deleting_the_edited_file_lets_restore_proceed(self, project):
        """ "asks you to delete it" """
        result = self._out_v1_v2(project)
        result.write_text("my hand edit\n")
        project.write("spec.txt", "v1\n")
        assert not project.zest("gen").ok
        result.unlink()
        r = project.zest("gen")
        assert r.ok, r
        assert result.read_text() == "generated from v1\n"
        assert project.count("gen") == 2

    def test_overwrites_created_file_written_by_zest(self, project):
        """ "it has a copy of the file's current content, because Zest wrote it" - for a `@creates` file."""
        header = self._creates_v1_v2(project)
        project.write("spec/regs.yaml", "v1\n")
        r = project.zest("regs", "block=uart")
        assert r.ok, r
        assert project.count("regs") == 2
        assert header.read_text() == "// uart from v1"

    def test_stops_when_you_edited_a_created_file(self, project):
        """ "Zest stops with an error that names the file and tells you to delete it or pass `--force`." """
        header = self._creates_v1_v2(project)
        header.write_text("// my hand edit\n")
        project.write("spec/regs.yaml", "v1\n")
        r = project.zest("regs", "block=uart")
        assert not r.ok, r
        assert "uart_regs.svh" in r.output
        assert _asks_to_delete_or_force(r), r
        assert header.read_text() == "// my hand edit\n"
        assert project.count("regs") == 2

    def test_force_overwrites_an_edited_created_file(self, project):
        """ "pass `--force`" """
        header = self._creates_v1_v2(project)
        header.write_text("// my hand edit\n")
        project.write("spec/regs.yaml", "v1\n")
        r = project.zest("regs", "block=uart", "--force")
        assert r.ok, r
        assert header.read_text() == "// uart from v1"
        assert project.count("regs") == 2

    def test_removing_an_edited_file_is_refused_too(self, project):
        """ "replaces or removes" - restoring a run that lacks a file would remove it."""
        project.zestfile(TEMPLATE_SHARED)
        assert project.zest("sim", "seed=1", "config=a").ok
        assert project.zest("sim", "seed=1", "config=b").ok
        extra = project.out_dir("sim", "seed=1", "config=b") / "only_b.txt"
        extra.write_text("my hand edit\n")
        r = project.zest("sim", "seed=1", "config=a")
        assert not r.ok, r
        assert "only_b.txt" in r.output and "--force" in r.output
        assert extra.read_text() == "my hand edit\n"
        assert project.zest("sim", "seed=1", "config=a", "--force").ok
        assert not extra.exists()

    def test_removing_a_file_zest_wrote_is_fine(self, project):
        """The contrast: Zest has a copy of the files it wrote, so it removes them without complaint."""
        project.zestfile(TEMPLATE_SHARED)
        assert project.zest("sim", "seed=1", "config=a").ok
        assert project.zest("sim", "seed=1", "config=b").ok
        r = project.zest("sim", "seed=1", "config=a")
        assert r.ok, r
        assert not (project.out_dir("sim", "seed=1", "config=a") / "only_b.txt").exists()

    def test_restoring_a_modifies_before_state_over_a_file_zest_recorded(self, project):
        """ "or recorded it as a `@modifies` *before* state" - those files are replaced without --force."""
        project.zestfile("""
            from pathlib import Path
            from zest import modifies
            from zest_testing import record

            _HERE = Path(__file__).parent

            @modifies("data.txt")
            def shout():
                record("shout")
                (_HERE / "data.txt").write_text((_HERE / "data.txt").read_text().upper())
        """)
        project.write("data.txt", "abc\n")
        assert project.zest("shout").ok
        project.write("data.txt", "abc\n")  # back to the recorded before state
        r = project.zest("shout")
        assert r.ok, r
        assert project.count("shout") == 1
        assert project.read("data.txt") == "ABC\n"

    def test_zest_does_not_ask_even_with_a_terminal(self, project):
        """ "Zest doesn't ask questions." - on a terminal it still stops with an error."""
        result = self._out_v1_v2(project)
        result.write_text("my hand edit\n")
        project.write("spec.txt", "v1\n")
        r = project.zest_tty("gen", input="y\n", timeout=60)
        assert r.code != 0, r
        assert "result.txt" in r.out
        assert result.read_text() == "my hand edit\n"

    def test_dependants_do_not_run_when_zest_stops(self, project):
        """ "Zest stops" """
        project.zestfile(
            textwrap.dedent(self.OUT_ZESTFILE)
            + textwrap.dedent("""
            def use(result=needs(gen)):
                record("use")
        """)
        )
        project.write("spec.txt", "v1\n")
        assert project.zest("use").ok
        project.write("spec.txt", "v2\n")
        assert project.zest("use").ok
        (project.out_dir("gen") / "result.txt").write_text("my hand edit\n")
        project.write("spec.txt", "v1\n")
        project.clear_events()
        r = project.zest("use")
        assert not r.ok, r
        assert project.count("use") == 0

    def test_an_extra_file_in_an_output_directory_means_the_run_isnt_up_to_date(self, project):
        """The inputs are unchanged, but the directory holds a file Zest didn't write, so the run is restored
        and the restore rule applies."""
        project.zestfile(self.OUT_ZESTFILE)
        project.write("spec.txt", "v1\n")
        assert project.zest("gen").ok
        out = project.out_dir("gen")
        (out / "mine.txt").write_text("my notes\n")
        r = project.zest("gen")
        assert not r.ok, r
        assert "mine.txt" in r.output and _asks_to_delete_or_force(r), r
        assert (out / "mine.txt").read_text() == "my notes\n"
        assert project.count("gen") == 1

    def test_the_first_unknown_files_are_named_and_the_rest_counted(self, project):
        project.zestfile(self.OUT_ZESTFILE)
        project.write("spec.txt", "v1\n")
        assert project.zest("gen").ok
        out = project.out_dir("gen")
        for n in range(1, 6):
            (out / f"mine{n}.txt").write_text("my notes\n")
        r = project.zest("gen")
        assert not r.ok, r
        assert "mine1.txt" in r.output and "mine3.txt" in r.output
        assert "mine4.txt" not in r.output
        assert "and 2 more" in r.output

    def test_paths_are_shown_relative_to_where_zest_was_started(self, project):
        project.zestfile(self.OUT_ZESTFILE)
        project.write("spec.txt", "v1\n")
        assert project.zest("gen").ok
        out = project.out_dir("gen")
        (out / "mine.txt").write_text("my notes\n")
        project.path("sub").mkdir()
        r = project.zest("-C", "sub", "gen")
        assert not r.ok, r
        assert os.path.relpath(out / "mine.txt", project.path("sub")) in r.output
        assert str(out / "mine.txt") not in r.output

    def test_an_unknown_file_among_several_locations_stops_the_restore_before_any_is_changed(self, project):
        """The restore changes nothing when a file of the second location is the one in the way."""
        project.zestfile("""
            from pathlib import Path
            from zest import Out, creates
            from zest_testing import record

            _HERE = Path(__file__).parent

            @creates("made.txt")
            def both(spec: Path = Path("spec.txt"), *, out: Out) -> Path:
                record("both", spec=spec.read_text())
                (out / "result.txt").write_text(spec.read_text())
                (_HERE / "made.txt").write_text(spec.read_text())
                return out / "result.txt"
        """)
        for text in ("A\n", "B\n"):
            project.write("spec.txt", text)
            assert project.zest("both").ok
        project.write("spec.txt", "A\n")
        result = project.out_dir("both") / "result.txt"
        project.write("made.txt", "my edit\n")
        r = project.zest("both")
        assert not r.ok, r
        assert "made.txt" in r.output
        assert project.read("made.txt") == "my edit\n"
        assert result.read_text() == "B\n"
        assert project.count("both") == 2


class TestReturnValuesPicklable:
    """ "Return values must be picklable, because they may be cached, or passed between processes and
    machines." """

    def test_restored_task_gives_dependants_its_return_value(self, project):
        project.zestfile("""
            from dataclasses import dataclass
            from pathlib import Path
            from zest import needs, Out
            from zest_testing import record

            @dataclass
            class Summary:
                passed: int
                names: list[str]

            def produce(*, out: Out) -> dict:
                record("produce")
                report = out / "report.txt"
                report.write_text("2 passed\\n")
                return {"summary": Summary(2, ["a", "b"]), "report": report, "ratio": 0.5}

            def show(value=needs(produce)):
                s = value["summary"]
                record("show", kind=type(s).__name__, passed=s.passed, names=s.names,
                       report=str(value["report"]), text=value["report"].read_text(),
                       ratio=value["ratio"])
        """)
        assert project.zest("show").ok
        r = project.zest("show")
        assert r.ok, r
        assert project.count("produce") == 1
        first, second = project.events("show")
        for key in ("kind", "passed", "names", "report", "text", "ratio"):
            assert second[key] == first[key], key
        assert second["kind"] == "Summary"
        assert second["text"] == "2 passed\n"

    def test_unpicklable_return_value_is_reported(self, project):
        # ASSUMPTION: a task whose return value can't be pickled fails, with an error that
        # names the task and says its return value isn't picklable. Its dependants don't run, and
        # nothing is cached, so the next invocation runs it again.
        project.zestfile("""
            from zest import needs, Out
            from zest_testing import record

            def produce(*, out: Out):
                record("produce")
                (out / "data.txt").write_text("data\\n")
                return (n for n in range(3))

            def show(value=needs(produce)):
                record("show")
        """)
        r = project.zest("show")
        assert not r.ok, r
        assert "produce" in r.output
        assert "pickl" in r.output.lower()
        assert project.count("show") == 0
        again = project.zest("show")
        assert not again.ok, again
        assert project.count("produce") == 2

    def test_uncached_task_return_value_must_be_picklable_too(self, project):
        """ "whether or not the task is cached" - a task with no outputs, which isn't cached."""
        # ASSUMPTION: same error as for a cached task.
        project.zestfile("""
            from zest import needs
            from zest_testing import record

            def produce():
                record("produce")
                return (n for n in range(3))

            def show(value=needs(produce)):
                record("show")
        """)
        r = project.zest("show")
        assert not r.ok, r
        assert project.count("produce") == 1
        assert "produce" in r.output and "pickl" in r.output.lower()
        assert project.count("show") == 0
