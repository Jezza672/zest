"""docs/Zestfiles.md, "# Using tasks from other Zestfiles".

The included Zestfiles use `sh("fake-tool pwd")` to show which directory their tasks run in: the
`fake-tool` event records its working directory.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import re
from pathlib import Path


def same(a, b) -> bool:
    return Path(a).resolve() == Path(b).resolve()


def tool_cwds(project) -> list[Path]:
    return [Path(e["cwd"]).resolve() for e in project.events("fake-tool")]


BUILD = """
    from zest import sh
    from zest_testing import record

    def build():
        record("build")
        sh("fake-tool pwd")
"""


class TestIncludeForms:
    """ "`include` loads another Zestfile, given its path relative to this one. Each line below is an
    alternative:" """

    def test_module_form(self, project):
        """ "`cmodel = include("cmodel")          # zest cmodel.build`\""""
        project.zestfile(BUILD, dir="cmodel")
        project.zestfile("""
            from zest import include

            cmodel = include("cmodel")
        """)
        r = project.zest("cmodel.build")
        assert r.ok, r
        assert project.count("build") == 1

    def test_single_task_form(self, project):
        """ "`build = include("cmodel").build     # zest build`\""""
        project.zestfile(BUILD, dir="cmodel")
        project.zestfile("""
            from zest import include

            build = include("cmodel").build
        """)
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 1

    def test_renamed_single_task_form(self, project):
        """ "`cbuild = include("cmodel").build    # zest cbuild`\""""
        project.zestfile(BUILD, dir="cmodel")
        project.zestfile("""
            from zest import include

            cbuild = include("cmodel").build
        """)
        r = project.zest("cbuild")
        assert r.ok, r
        assert project.count("build") == 1

    def test_single_task_form_doesnt_also_bring_in_the_original_name(self, project):
        """ "`cbuild = include("cmodel").build    # zest cbuild`\""""
        # ASSUMPTION: the task is known only by the name it is bound to, so `zest build` isn't a task.
        project.zestfile(BUILD, dir="cmodel")
        project.zestfile("""
            from zest import include

            cbuild = include("cmodel").build
        """)
        r = project.zest("build")
        assert not r.ok, r
        assert project.count("build") == 0
        # Control: the task is there under the name it is bound to.
        assert project.zest("cbuild").ok
        assert project.count("build") == 1

    def test_module_form_brings_in_every_task(self, project):
        """ "`cmodel = include("cmodel")          # zest cmodel.build`\""""
        project.zestfile(
            """
            from zest_testing import record

            def build():
                record("build")

            def lint():
                record("lint")
        """,
            dir="cmodel",
        )
        project.zestfile("""
            from zest import include

            cmodel = include("cmodel")
        """)
        assert project.zest("cmodel.build", "cmodel.lint").ok
        assert project.count("build") == 1 and project.count("lint") == 1

    def test_included_task_is_listed_under_its_name(self, project):
        """ "`zest cmodel.build`" - the task list shows tasks by the name they're run with."""
        project.zestfile(
            """
            def build():
                \"\"\"Build the C model.\"\"\"
        """,
            dir="cmodel",
        )
        project.zestfile("""
            from zest import include

            cmodel = include("cmodel")
        """)
        r = project.zest("--list")
        assert r.ok, r
        assert re.search(r"\bcmodel\.build\b", r.output), r

    def test_include_is_relative_to_the_including_zestfile(self, project):
        """ "given its path relative to this one" - including from an included Zestfile."""
        # ASSUMPTION: tasks of a Zestfile that an included Zestfile includes are named with both
        # prefixes, `outer.inner.task`.
        project.zestfile(BUILD, dir="outer/inner")
        project.zestfile(
            """
            from zest import include

            inner = include("inner")
        """,
            dir="outer",
        )
        project.zestfile("""
            from zest import include

            outer = include("outer")
        """)
        r = project.zest("outer.inner.build")
        assert r.ok, r
        assert project.count("build") == 1
        assert tool_cwds(project) == [project.path("outer/inner").resolve()]


class TestIncludePaths:
    """ "The path can be any directory, including `../shared` or names that aren't valid Python
    identifiers." """

    def test_parent_relative_path(self, project):
        """ "The path can be any directory, including `../shared`\""""
        project.zestfile(BUILD, dir="shared")
        project.zestfile(
            """
            from zest import include

            shared = include("../shared")
        """,
            dir="app",
        )
        r = project.zest("shared.build", cwd="app")
        assert r.ok, r
        assert project.count("build") == 1
        assert tool_cwds(project) == [project.path("shared").resolve()]

    def test_directory_name_that_isnt_a_python_identifier(self, project):
        """ "The path can be any directory, including ... names that aren't valid Python identifiers.\""""
        project.zestfile(BUILD, dir="my-lib.v2")
        project.zestfile("""
            from zest import include

            lib = include("my-lib.v2")
        """)
        r = project.zest("lib.build")
        assert r.ok, r
        assert project.count("build") == 1
        assert tool_cwds(project) == [project.path("my-lib.v2").resolve()]

    def test_nested_directory_path(self, project):
        """ "The path can be any directory\""""
        project.zestfile(BUILD, dir="cores/cpu")
        project.zestfile("""
            from zest import include

            cpu = include("cores/cpu")
        """)
        r = project.zest("cpu.build")
        assert r.ok, r
        assert project.count("build") == 1


class TestIncludedTasksUseTheirOwnContext:
    """ "An included Zestfile's tasks run in their own directory and use their own `@parameter`
    definitions." """

    def test_task_runs_in_its_own_directory(self, project):
        """ "An included Zestfile's tasks run in their own directory\""""
        project.zestfile(BUILD, dir="cmodel")
        project.zestfile("""
            from zest import include, sh

            cmodel = include("cmodel")

            def here():
                sh("fake-tool pwd")
        """)
        r = project.zest("cmodel.build", "here")
        assert r.ok, r
        cwds = tool_cwds(project)
        assert sorted(cwds) == sorted([project.path("cmodel").resolve(), project.path(".").resolve()])

    def test_relative_paths_are_relative_to_the_included_zestfile(self, project):
        """ "An included Zestfile's tasks run in their own directory\""""
        project.write("cmodel/model.cfg", "included\n")
        project.write("model.cfg", "outer\n")
        project.zestfile(
            """
            from pathlib import Path
            from zest_testing import record

            def build(cfg: Path = Path("model.cfg")):
                record("build", text=cfg.read_text())
        """,
            dir="cmodel",
        )
        project.zestfile("""
            from zest import include

            cmodel = include("cmodel")
        """)
        r = project.zest("cmodel.build")
        assert r.ok, r
        assert [e["text"] for e in project.events("build")] == ["included\n"]

    def test_each_zestfile_uses_its_own_parameter_definition(self, project):
        """ "use their own `@parameter` definitions\""""
        project.zestfile(
            """
            from zest import parameter
            from zest_testing import record

            @parameter
            def top(name: str = "inner-default") -> str:
                return "inner:" + name

            def build(top):
                record("build", top=top)
        """,
            dir="cmodel",
        )
        project.zestfile("""
            from zest import include, parameter
            from zest_testing import record

            cmodel = include("cmodel")

            @parameter
            def top(name: str = "outer-default") -> str:
                return "outer:" + name

            def main(top):
                record("main", top=top)
        """)
        r = project.zest("main", "cmodel.build")
        assert r.ok, r
        assert [e["top"] for e in project.events("main")] == ["outer:outer-default"]
        assert [e["top"] for e in project.events("build")] == ["inner:inner-default"]

    def test_each_converts_a_shared_command_line_value_itself(self, project):
        """ "use their own `@parameter` definitions\""""
        project.zestfile(
            """
            from zest import parameter
            from zest_testing import record

            @parameter
            def top(name: str = "x") -> str:
                return "inner:" + name

            def build(top):
                record("build", top=top)
        """,
            dir="cmodel",
        )
        project.zestfile("""
            from zest import include, parameter
            from zest_testing import record

            cmodel = include("cmodel")

            @parameter
            def top(name: str = "x") -> str:
                return "outer:" + name

            def main(top):
                record("main", top=top)
        """)
        r = project.zest("main", "cmodel.build", "top=alu")
        assert r.ok, r
        assert [e["top"] for e in project.events("main")] == ["outer:alu"]
        assert [e["top"] for e in project.events("build")] == ["inner:alu"]


class TestRunByPath:
    """ "You can also run any task in any Zestfile by path, without including it: `zest
    cores/cpu:build`." """

    def test_task_in_a_zestfile_that_isnt_included(self, project):
        """ "You can also run any task in any Zestfile by path, without including it: `zest cores/cpu:build`.\""""
        project.zestfile(BUILD, dir="cores/cpu")
        project.zestfile("""
            from zest_testing import record

            def unrelated():
                record("unrelated")
        """)
        r = project.zest("cores/cpu:build")
        assert r.ok, r
        assert project.count("build") == 1
        assert project.count("unrelated") == 0
        assert tool_cwds(project) == [project.path("cores/cpu").resolve()]

    def test_by_path_without_a_zestfile_in_the_current_directory(self, project):
        """ "You can also run any task in any Zestfile by path\""""
        # ASSUMPTION: a path names the Zestfile to use, so the current directory needn't have one.
        project.zestfile(BUILD, dir="cores/cpu")
        r = project.zest("cores/cpu:build")
        assert r.ok, r
        assert project.count("build") == 1

    def test_by_path_from_another_directory(self, project):
        """ "You can also run any task in any Zestfile by path\""""
        # ASSUMPTION: the path is relative to the directory zest was run from, like other paths
        # given on the command line.
        project.zestfile(BUILD, dir="cores/cpu")
        project.write("other/placeholder.txt", "")
        r = project.zest("../cores/cpu:build", cwd="other")
        assert r.ok, r
        assert project.count("build") == 1


class TestNearestZestfile:
    """ "If you don't give a path, `zest` uses the nearest Zestfile in the current directory or above it." """

    def _setup(self, project):
        project.zestfile("""
            from zest_testing import record

            def top_task():
                record("top_task")
        """)
        project.zestfile(
            """
            from zest_testing import record

            def sub_task():
                record("sub_task")
        """,
            dir="sub",
        )
        project.write("sub/deeper/readme.txt", "no Zestfile here\n")

    def test_current_directory(self, project):
        """ "the nearest Zestfile in the current directory\""""
        self._setup(project)
        assert project.zest("top_task").ok
        assert project.zest("sub_task", cwd="sub").ok
        assert project.count("top_task") == 1 and project.count("sub_task") == 1

    def test_above_the_current_directory(self, project):
        """ "the nearest Zestfile in the current directory or above it\""""
        self._setup(project)
        r = project.zest("sub_task", cwd="sub/deeper")
        assert r.ok, r
        assert project.count("sub_task") == 1

    def test_nearest_one_is_used_not_a_farther_one(self, project):
        """ "zest uses the nearest Zestfile\""""
        # ASSUMPTION: only the nearest Zestfile's tasks are available; a farther Zestfile isn't merged in.
        self._setup(project)
        r = project.zest("top_task", cwd="sub/deeper")
        assert not r.ok, r
        assert project.count("top_task") == 0
        # Control: the nearest Zestfile's own task does run from there.
        assert project.zest("sub_task", cwd="sub/deeper").ok
        assert project.count("sub_task") == 1
