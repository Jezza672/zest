"""docs/Zestfiles.md, "# Working directories".

The Zestfile lives in `proj/`. Each test runs zest from somewhere else (a directory below the
Zestfile, or the project root with `proj:task`), to show that relative paths follow the Zestfile and
not the directory zest was started from.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

from pathlib import Path

import pytest

# (directory to run zest from, how to name the task) - both reach `proj/Zestfile.py`.
FROM = pytest.mark.parametrize(
    "cwd, prefix",
    [("proj/sub", ""), (".", "proj:")],
    ids=["from-below-the-zestfile", "from-the-parent-by-path"],
)


@pytest.fixture(autouse=True)
def _directories(project):
    """`proj/sub` (below the Zestfile) always exists, so zest can be started there."""
    project.path("proj/sub").mkdir(parents=True)


def same(a, b) -> bool:
    return Path(a).resolve() == Path(b).resolve()


class TestRelativeToTheZestfile:
    """ "Relative paths in a Zestfile are relative to the directory of the Zestfile that defines the
    task, wherever `zest` was run from." """

    @FROM
    def test_source_paths(self, project, cwd, prefix):
        """ "That covers paths in `source(...)`\""""
        # ASSUMPTION: a static `source` yields a list of the matching files as Paths.
        project.write("proj/sub/config.toml", "wrong = true\n")
        project.write("proj/config.toml", "right = true\n")
        project.write("proj/configs/a.yaml", "a: 1\n")
        project.zestfile(
            """
            from pathlib import Path
            from zest import source, needs
            from zest_testing import record

            configs = source("config.toml", "configs/*.yaml")

            def show(files=needs(configs)):
                record("show", files=sorted(str(f) for f in files),
                       absolute=all(Path(f).is_absolute() for f in files))
        """,
            dir="proj",
        )
        r = project.zest(f"{prefix}show", cwd=cwd)
        assert r.ok, r
        (event,) = project.events("show")
        assert event["absolute"]
        assert sorted(Path(f).resolve() for f in event["files"]) == sorted(
            [project.path("proj/config.toml").resolve(), project.path("proj/configs/a.yaml").resolve()]
        )

    @FROM
    def test_creates_paths(self, project, cwd, prefix):
        """ "That covers paths in ... `@creates`\""""
        project.zestfile(
            """
            from zest import creates, sh

            @creates("gen/regs.txt")
            def regs():
                sh("fake-tool write gen/regs.txt generated")
        """,
            dir="proj",
        )
        r = project.zest(f"{prefix}regs", cwd=cwd)
        assert r.ok, r
        assert project.read("proj/gen/regs.txt") == "generated"
        assert not project.path(f"{cwd}/gen").exists()

    @FROM
    def test_modifies_paths(self, project, cwd, prefix):
        """ "That covers paths in ... `@modifies`\""""
        project.write("proj/rtl/a.sv", "module a;\n")
        project.write("proj/sub/rtl/a.sv", "module decoy;\n")
        project.zestfile(
            """
            from zest import modifies, sh
            from zest_testing import record

            @modifies("rtl/*.sv")
            def fmt():
                record("fmt")
                sh("fake-tool append rtl/a.sv formatted")
        """,
            dir="proj",
        )
        first = project.zest(f"{prefix}fmt", cwd=cwd)
        assert first.ok, first
        assert project.read("proj/rtl/a.sv") == "module a;\nformatted\n"
        assert project.read("proj/sub/rtl/a.sv") == "module decoy;\n"
        # The matched files were recorded: asking again finds the change already applied.
        second = project.zest(f"{prefix}fmt", cwd=cwd)
        assert second.ok, second
        assert project.count("fmt") == 1
        assert project.read("proj/rtl/a.sv") == "module a;\nformatted\n"

    @FROM
    def test_output_templates(self, project, cwd, prefix):
        """ "That covers paths in ... `Path` defaults, output templates, and commands run with `sh`.\""""
        project.zestfile(
            """
            from zest import Out
            from zest_testing import record

            def sim(seed: int = 1, *, out: Out = ".build/sim/seed_{seed}/"):
                record("sim", out=str(out))
                (out / "result.txt").write_text("done")
        """,
            dir="proj",
        )
        r = project.zest(f"{prefix}sim", "seed=3", cwd=cwd)
        assert r.ok, r
        (event,) = project.events("sim")
        assert same(event["out"], project.path("proj/.build/sim/seed_3"))
        assert project.read("proj/.build/sim/seed_3/result.txt") == "done"
        assert not project.path(f"{cwd}/.build").exists() or same(project.path(cwd), project.path("proj"))
        where = project.zest(f"{prefix}sim", "seed=3", "--where", cwd=cwd)
        assert where.ok, where
        assert same(where.out.strip(), project.path("proj/.build/sim/seed_3"))

    @FROM
    def test_path_defaults(self, project, cwd, prefix):
        """ "That covers paths in ... `Path` defaults\""""
        project.write("proj/flows/synth.cfg", "effort = low\n")
        project.write("proj/sub/flows/synth.cfg", "effort = decoy\n")
        project.zestfile(
            """
            from pathlib import Path
            from zest import test
            from zest_testing import record

            @test
            def check(recipe: Path = Path("flows/synth.cfg")):
                record("check", recipe=str(recipe), text=recipe.read_text())
        """,
            dir="proj",
        )
        r = project.zest(f"{prefix}check", cwd=cwd)
        assert r.ok, r
        (event,) = project.events("check")
        assert same(event["recipe"], project.path("proj/flows/synth.cfg"))
        assert event["text"] == "effort = low\n"
        # The default Path is an input: editing the file in the Zestfile's directory reruns the task.
        project.write("proj/flows/synth.cfg", "effort = high\n")
        assert project.zest(f"{prefix}check", cwd=cwd).ok
        assert [e["text"] for e in project.events("check")] == ["effort = low\n", "effort = high\n"]

    @FROM
    def test_sh_commands(self, project, cwd, prefix):
        """ "That covers paths in ... commands run with `sh`.\""""
        project.zestfile(
            """
            from zest import sh

            def where():
                sh("fake-tool pwd")
                sh("fake-tool write made-here.txt hi")
        """,
            dir="proj",
        )
        r = project.zest(f"{prefix}where", cwd=cwd)
        assert r.ok, r
        (event,) = project.events("fake-tool")[:1]
        assert same(event["cwd"], project.path("proj"))
        assert project.read("proj/made-here.txt") == "hi"


class TestPathsPassedToTasksAreAbsolute:
    """ "The paths Zest passes to a task, such as sources, outputs and dependency results, are
    absolute, so a task can safely run commands in another directory with `sh(..., cwd=out)`." """

    @FROM
    def test_outputs_and_dependency_results_are_absolute(self, project, cwd, prefix):
        """ "The paths Zest passes to a task, such as sources, outputs and dependency results, are absolute\""""
        project.write("proj/inputs/in.txt", "input\n")
        project.zestfile(
            """
            from pathlib import Path
            from zest import needs, source, Out
            from zest_testing import record

            inputs = source("inputs/*.txt")

            def generate(*, out: Out) -> Path:
                path = out / "name.txt"
                path.write_text("John")
                record("generate", out=str(out), out_absolute=out.is_absolute())
                return path

            def consume(name_file=needs(generate), srcs=needs(inputs), *, out: Out):
                record("consume",
                       result=str(name_file), result_absolute=name_file.is_absolute(),
                       src_absolute=all(Path(s).is_absolute() for s in srcs),
                       out_absolute=out.is_absolute())
        """,
            dir="proj",
        )
        r = project.zest(f"{prefix}consume", cwd=cwd)
        assert r.ok, r
        assert project.events("generate")[0]["out_absolute"]
        (consume,) = project.events("consume")
        assert consume["result_absolute"] and consume["src_absolute"] and consume["out_absolute"]
        assert Path(consume["result"]).read_text() == "John"

    @FROM
    def test_sh_in_another_directory_can_use_the_paths(self, project, cwd, prefix):
        """ "so a task can safely run commands in another directory with `sh(..., cwd=out)`\""""
        project.zestfile(
            """
            import json
            from pathlib import Path
            from zest import needs, sh, Out
            from zest_testing import record

            def generate(*, out: Out) -> Path:
                path = out / "name.txt"
                path.write_text("John")
                return path

            def consume(name_file=needs(generate), *, out: Out):
                r = sh(t"fake-tool argv {name_file}", cwd=out)
                arg = Path(json.loads(r.out)[0])
                record("consume", exists=arg.exists(), text=arg.read_text())
                sh(t"fake-tool pwd", cwd=out)
        """,
            dir="proj",
        )
        r = project.zest(f"{prefix}consume", cwd=cwd)
        assert r.ok, r
        (event,) = project.events("consume")
        assert event["exists"]
        assert event["text"] == "John"
        pwd = project.events("fake-tool")[-1]["cwd"]
        assert not same(pwd, project.path("proj"))


class TestCommandLinePaths:
    """ "Paths given on the command line are relative to the directory you ran `zest` from, so
    tab-completed paths work from anywhere." """

    TASK = """
        from pathlib import Path
        from zest_testing import record

        def show(p: Path):
            record("show", path=str(p), text=p.read_text())
    """

    def test_relative_to_the_invoking_directory(self, project):
        """ "Paths given on the command line are relative to the directory you ran `zest` from\""""
        project.zestfile(self.TASK, dir="proj")
        project.write("proj/data.txt", "at the Zestfile\n")
        project.write("proj/sub/data.txt", "at the invoking directory\n")
        r = project.zest("show", "p=data.txt", cwd="proj/sub")
        assert r.ok, r
        (event,) = project.events("show")
        assert event["text"] == "at the invoking directory\n"
        assert same(event["path"], project.path("proj/sub/data.txt"))

    def test_from_outside_the_zestfiles_directory(self, project):
        """ "so tab-completed paths work from anywhere\""""
        project.zestfile(self.TASK, dir="proj")
        project.write("proj/data.txt", "at the Zestfile\n")
        project.write("elsewhere/data.txt", "at the invoking directory\n")
        r = project.zest("proj:show", "p=data.txt", cwd="elsewhere")
        assert r.ok, r
        (event,) = project.events("show")
        assert event["text"] == "at the invoking directory\n"

    def test_the_task_sees_an_absolute_path(self, project):
        """ "The paths Zest passes to a task ... are absolute\""""
        # ASSUMPTION: a `Path` parameter given on the command line reaches the task as an absolute path.
        project.zestfile(self.TASK, dir="proj")
        project.write("proj/sub/data.txt", "x\n")
        r = project.zest("show", "p=data.txt", cwd="proj/sub")
        assert r.ok, r
        assert Path(project.events("show")[0]["path"]).is_absolute()

    def test_a_path_with_dot_dot(self, project):
        """ "Paths given on the command line are relative to the directory you ran `zest` from\""""
        project.zestfile(self.TASK, dir="proj")
        project.write("proj/sub/deeper/x.txt", "x\n")
        project.write("proj/sub/y.txt", "y\n")
        r = project.zest("show", "p=../y.txt", cwd="proj/sub/deeper")
        assert r.ok, r
        assert project.events("show")[0]["text"] == "y\n"
