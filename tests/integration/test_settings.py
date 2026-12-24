"""docs/Zestfiles.md, "# Settings".

`cpus` is the setting most tests use to prove precedence: the most tasks that ever run at once,
seen by the tasks themselves, equals the value in force. Each test or class docstring quotes the
sentence(s) of the guide that it checks.
"""

import os
import subprocess
import textwrap

ACTIVITY = textwrap.dedent("""
    import os, time
    from pathlib import Path
    from zest_testing import record

    def _work(label, seconds=0.5):
        d = Path(os.environ["ZEST_TEST_BARRIERS"]).parent / "active"
        d.mkdir(parents=True, exist_ok=True)
        mine = d / f"{label}-{os.getpid()}"
        mine.touch()
        n = len(list(d.iterdir()))
        time.sleep(seconds)
        n = max(n, len(list(d.iterdir())))
        mine.unlink()
        record("active", label=str(label), n=n)
""")

WORK = ACTIVITY + textwrap.dedent("""
    from zest import each

    def work(i: int = each(range(8))):
        _work(i)
""")

SETTINGS_WORK = WORK.replace("from zest import each", "from zest import each, settings\n\nsettings(cpus=2)")


def peak(project) -> int:
    return max(e["n"] for e in project.events("active"))


def peak_with(project, *args, **kwargs) -> int:
    project.clear_events()
    r = project.zest("work", *args, **kwargs)
    assert r.ok, r
    assert project.count("active") == 8
    return peak(project)


class TestPrecedence:
    """ "Each place wins over the ones after it: 1. a command-line flag, 2. an environment variable,
    3. `zest.local.toml`, 4. the Zestfile, with `settings(...)`, 5. `[tool.zest]` in `pyproject.toml`." """

    def _all_places(self, project):
        project.zestfile(SETTINGS_WORK)  # cpus = 2
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")  # cpus = 1
        project.write("zest.local.toml", "[tool.zest]\ncpus = 3\n")  # cpus = 3

    def test_pyproject_alone(self, project):
        """ "5. `[tool.zest]` in `pyproject.toml`" (and `cache-size = "20GB"` style tables)."""
        project.zestfile(WORK)
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")
        assert peak_with(project) == 1

    def test_the_zestfile_beats_pyproject(self, project):
        """ "4. the Zestfile, with `settings(...)`" wins over "5. `[tool.zest]` in `pyproject.toml`.\""""
        project.zestfile(SETTINGS_WORK)
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")
        assert peak_with(project) == 2

    def test_local_toml_beats_the_zestfile(self, project):
        """ "3. `zest.local.toml`, for your own settings" wins over "4. the Zestfile\""""
        self._all_places(project)
        assert peak_with(project) == 3

    def test_the_environment_beats_local_toml(self, project):
        """ "2. an environment variable, named `ZEST_` followed by the setting's name in capitals\""""
        self._all_places(project)
        assert peak_with(project, env={"ZEST_CPUS": "4"}) == 4

    def test_the_flag_beats_the_environment(self, project):
        """ "1. a command-line flag, for the settings that have one" wins over "2. an environment variable\""""
        self._all_places(project)
        assert peak_with(project, "-j", "5", env={"ZEST_CPUS": "4"}) == 5

    def test_a_setting_not_given_in_a_higher_place_falls_through(self, project):
        """ "Each place wins over the ones after it\" - only for the settings it sets."""
        project.zestfile(SETTINGS_WORK)
        project.write("pyproject.toml", '[tool.zest]\ncpus = 1\ncache-size = "20GB"\n')
        project.write("zest.local.toml", '[tool.zest]\ncache-size = "50GB"\n')
        assert peak_with(project) == 2  # cpus: the Zestfile beats pyproject; local.toml doesn't set it


class TestWhereTheyAreRead:
    """ "Settings apply to the whole project, so they are read only from the project root: from its
    `pyproject.toml`, and from the `zest.local.toml` and Zestfile there, if it has them." """

    def test_from_the_pyproject_above_the_zestfile(self, project):
        """ "the nearest directory that contains a `pyproject.toml`, looking from the Zestfile's own
        directory upwards\""""
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")
        project.zestfile(WORK, dir="sub/deeper")
        assert peak_with(project, cwd="sub/deeper") == 1

    def test_a_pyproject_nearer_the_zestfile_is_the_root(self, project):
        """ "The nearest directory\" - a nearer `pyproject.toml` is the project root, so a farther one isn't read."""
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")
        project.write("sub/pyproject.toml", "[tool.zest]\ncpus = 2\n")
        project.zestfile(WORK, dir="sub")
        assert peak_with(project, cwd="sub") == 2

    def test_from_the_git_root_without_a_pyproject(self, project):
        """ "If there isn't one, it is the root of the git repository\""""
        subprocess.run(["git", "init", "-q"], cwd=project.root, check=True)
        project.write("zest.local.toml", "[tool.zest]\ncpus = 1\n")
        project.zestfile(WORK, dir="sub")
        assert peak_with(project, cwd="sub") == 1

    def test_from_the_zestfiles_directory_without_either(self, project):
        """ "and failing that, the Zestfile's own directory\""""
        project.write("zest.local.toml", "[tool.zest]\ncpus = 1\n")
        project.zestfile(WORK)
        assert peak_with(project) == 1

    def test_settings_outside_the_project_root_are_ignored(self, project):
        """ "they are read only from the project root\" - a Zestfile and `zest.local.toml` below it don't count."""
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")
        project.write("sub/zest.local.toml", "[tool.zest]\ncpus = 4\n")
        project.zestfile(WORK, dir="sub")
        project.zestfile("from zest import include\n\nlib = include('sub')\n")
        project.clear_events()
        r = project.zest("lib.work")
        assert r.ok, r
        assert peak(project) == 1

    def test_settings_in_an_included_zestfile_are_ignored(self, project):
        """ "they are read only from the project root: from its `pyproject.toml`, and from the
        `zest.local.toml` and Zestfile there\""""
        project.write("pyproject.toml", "[tool.zest]\ncpus = 1\n")
        project.zestfile("from zest import include\n\nlib = include('lib')\n")
        project.zestfile(SETTINGS_WORK, dir="lib")  # settings(cpus=2), not at the root
        project.clear_events()
        r = project.zest("lib.work")
        assert r.ok, r
        assert peak(project) == 1

    def test_the_root_zestfile_and_local_toml_are_read(self, project):
        """ "and from the `zest.local.toml` and Zestfile there, if it has them\""""
        project.write("pyproject.toml", "")
        project.zestfile(SETTINGS_WORK)
        assert peak_with(project) == 2
        project.write("zest.local.toml", "[tool.zest]\ncpus = 1\n")
        assert peak_with(project) == 1


class TestEnvironmentNames:
    """ "an environment variable, named `ZEST_` followed by the setting's name in capitals, with `_` in
    place of `-`, e.g. `ZEST_CACHE_SIZE=20GB`" """

    def test_underscore_for_hyphen(self, project):
        """ "`ZEST_CACHE_SIZE=20GB`\" for `cache-size` - a small limit evicts, so the setting is read."""
        project.zestfile(EVICT)
        assert project.zest("costly", env={"ZEST_CACHE_SIZE": "150KB"}).ok
        assert project.zest("cheap", env={"ZEST_CACHE_SIZE": "150KB"}).ok
        r = project.zest("costly", "cheap", env={"ZEST_CACHE_SIZE": "150KB"})
        assert r.ok, r
        assert project.count("cheap") == 2 and project.count("costly") == 1

    def test_local_resources_from_the_environment(self, project):
        """ "`ZEST_LOCAL_RESOURCES`: `_` in place of `-`\""""
        # ASSUMPTION: a table setting in an environment variable is written as a TOML inline table. Open question
        # on issue #55.
        project.zestfile(
            ACTIVITY
            + textwrap.dedent("""
            from zest import each, uses

            @uses(mem_gb=8)
            def work(i: int = each(range(4))):
                _work(i)
        """)
        )
        project.clear_events()
        r = project.zest("work", "-j", "8", env={"ZEST_LOCAL_RESOURCES": "{ mem_gb = 16 }"})
        assert r.ok, r
        assert peak(project) == 2


EVICT = """
    import time
    from zest import Out
    from zest_testing import record

    def costly(*, out: Out):
        record("costly")
        time.sleep(0.5)
        (out / "c.bin").write_text("c" * 100_000)

    def cheap(*, out: Out):
        record("cheap")
        (out / "d.bin").write_text("d" * 100_000)
"""


class TestSizes:
    """ "Sizes are written like `500MB` or `20GB`, and a plain number means bytes." """

    def _evicts(self, project, **kw) -> bool:
        """Whether a cache limit makes the second invocation rerun `cheap` (the cache is over its limit)."""
        assert project.zest("costly", **kw).ok
        assert project.zest("cheap", **kw).ok
        assert project.zest("costly", "cheap", **kw).ok
        assert project.count("costly") >= 1 and project.count("cheap") >= 1
        return project.count("cheap") == 2

    def test_a_size_with_a_unit(self, project):
        """ "written like `500MB` or `20GB`\""""
        project.zestfile(EVICT)
        project.write("pyproject.toml", '[tool.zest]\ncache-size = "150KB"\n')
        assert self._evicts(project)

    def test_a_large_size_doesnt_evict(self, project):
        """ "`cache-size = "20GB"`\" - the contrast for the test above."""
        project.zestfile(EVICT)
        project.write("pyproject.toml", '[tool.zest]\ncache-size = "20GB"\n')
        assert not self._evicts(project)
        assert project.count("cheap") == 1 and project.count("costly") == 1

    def test_a_plain_number_means_bytes(self, project):
        """ "a plain number means bytes\""""
        project.zestfile(EVICT)
        project.write("pyproject.toml", "[tool.zest]\ncache-size = 150000\n")
        assert self._evicts(project)

    def test_in_a_zestfile(self, project):
        """ "In a Zestfile, the same setting is written `settings(cache_size="20GB")`.\""""
        project.zestfile('from zest import settings\n\nsettings(cache_size="150KB")\n' + textwrap.dedent(EVICT))
        assert self._evicts(project)

    def test_the_zestfile_spelling_with_a_large_size(self, project):
        """ "`settings(cache_size="20GB")`\""""
        project.zestfile('from zest import settings\n\nsettings(cache_size="20GB")\n' + textwrap.dedent(EVICT))
        assert not self._evicts(project)
        assert project.count("cheap") == 1 and project.count("costly") == 1


class TestEachSetting:
    """The rows of the settings table."""

    def test_cpus_and_the_j_flag(self, project):
        """ "`cpus` | `-j` | How many CPUs local tasks may use in total.\""""
        project.zestfile(WORK)
        assert peak_with(project, "-j", "2") == 2
        assert peak_with(project, env={"ZEST_CPUS": "3"}) == 3

    def test_cpus_default_is_the_machines_cpus(self, project):
        """ "`cpus` ... Default: the number of CPUs on the machine\""""
        # Assumes the test machine has at least 2 CPUs (wiki Details, Tests and the pytest plugin).
        project.zestfile(
            ACTIVITY
            + textwrap.dedent("""
            from zest import each
            from zest_testing import barrier

            def work(i: int = each(range(2))):
                barrier("two", 2)
                record("work")
        """)
        )
        assert project.zest("work").ok
        assert project.count("work") == 2

    FARM = """
        from zest import executor, each

        executor("farm", submit="fake-farm --cpus {cpus} --wait -- {command}")

        def work(i: int = each(range(2))):
            record("work")
    """

    def test_executor_as_one_name(self, project):
        """ "`executor` | `--on` | ... one name\""""
        project.zestfile("from zest_testing import record\n" + textwrap.dedent(self.FARM))
        project.write("pyproject.toml", '[tool.zest]\nexecutor = "farm"\n')
        r = project.zest("work")
        assert r.ok, r
        assert project.count("fake-farm.submit") == 2

    def test_executor_as_a_list(self, project):
        """ "`executor` ... a list such as `["local", "farm"]` (`--on=local,farm`)\""""
        project.zestfile(
            "from zest_testing import record, barrier\n"
            + textwrap.dedent(self.FARM).replace('record("work")', 'barrier("b", 2)\n    record("work")')
        )
        project.write("pyproject.toml", '[tool.zest]\nexecutor = ["local", "farm"]\ncpus = 1\n')
        r = project.zest("work")
        assert r.ok, r
        assert project.count("work") == 2
        assert project.count("fake-farm.submit") == 1

    def test_executor_all(self, project):
        """ "`executor` ... or `all`\""""
        project.zestfile("from zest_testing import record\n" + textwrap.dedent(self.FARM))
        project.write("pyproject.toml", '[tool.zest]\nexecutor = "all"\n')
        r = project.zest("work")
        assert r.ok, r
        assert project.count("work") == 2
        assert project.count("fake-farm.submit") == 0  # `local` comes first and has room

    def test_executor_default_is_each_tasks_own(self, project):
        """ "`executor` ... Default: each task's own\""""
        project.zestfile(
            "from zest_testing import record\nfrom zest import runs_on\n"
            + textwrap.dedent(self.FARM).replace("def work", '@runs_on("farm")\ndef work')
        )
        r = project.zest("work")
        assert r.ok, r
        assert project.count("fake-farm.submit") == 2

    def test_flag_beats_the_executor_setting(self, project):
        """ "`executor` | `--on`\" - the flag wins."""
        project.zestfile("from zest_testing import record\n" + textwrap.dedent(self.FARM))
        project.write("pyproject.toml", '[tool.zest]\nexecutor = "farm"\n')
        r = project.zest("work", "--on=local")
        assert r.ok, r
        assert project.count("work") == 2
        assert project.count("fake-farm.submit") == 0

    def test_local_resources(self, project):
        """ "`local-resources` | | Other limits on the local machine, such as `{ mem_gb = 16 }`.\""""
        project.zestfile(
            ACTIVITY
            + textwrap.dedent("""
            from zest import each, uses

            @uses(mem_gb=8)
            def work(i: int = each(range(4))):
                _work(i)
        """)
        )
        project.write("pyproject.toml", "[tool.zest]\nlocal-resources = { mem_gb = 16 }\n")
        project.clear_events()
        r = project.zest("work", "-j", "8")
        assert r.ok, r
        assert peak(project) == 2

    OUT = """
        from zest import Out
        from zest_testing import record

        def build(*, out: Out):
            record("build", out=str(out))
            (out / "x.txt").write_text("x")
    """

    def test_output_dir_default_is_zest_out(self, project):
        """ "`output-dir` ... Default: `zest-out`\""""
        project.zestfile(self.OUT)
        assert project.zest("build").ok
        assert "zest-out" in project.events("build")[0]["out"]

    def test_output_dir_relative_is_next_to_each_zestfile(self, project):
        """ "A relative path is resolved next to each Zestfile.\""""
        project.write("pyproject.toml", '[tool.zest]\noutput-dir = "built"\n')
        project.zestfile("from zest import include\n\nlib = include('lib')\n" + textwrap.dedent(self.OUT))
        project.zestfile(self.OUT, dir="lib")
        assert project.zest("build", "lib.build").ok
        outs = [e["out"] for e in project.events("build")]
        assert any(o.startswith(str(project.path("built").resolve())) for o in outs), outs
        assert any(o.startswith(str(project.path("lib/built").resolve())) for o in outs), outs
        assert not any("zest-out" in o for o in outs), outs

    def test_output_dir_absolute_gets_each_zestfiles_path_beneath_it(self, project, tmp_path):
        """ "An absolute path gets each Zestfile's path within the project added beneath it.\""""
        target = tmp_path / "elsewhere"
        project.write("pyproject.toml", f'[tool.zest]\noutput-dir = "{target}"\n')
        project.zestfile(self.OUT, dir="sub/lib")
        assert project.zest("build", cwd="sub/lib").ok
        out = project.events("build")[0]["out"]
        assert out.startswith((str(target.resolve()), str(target))), out
        assert "sub/lib" in out, out
        assert (target / "sub" / "lib").exists() or (target.resolve() / "sub" / "lib").exists()

    def test_scratch_dir(self, project, tmp_path):
        """ "`scratch-dir` ... Where `Scratch` directories go.\""""
        target = tmp_path / "scratchy"
        target.mkdir()
        project.write("pyproject.toml", f'[tool.zest]\nscratch-dir = "{target}"\n')
        project.zestfile("""
            from zest import Scratch
            from zest_testing import record

            def run(*, tmp: Scratch):
                record("run", tmp=str(tmp))
        """)
        assert project.zest("run").ok
        tmp = project.events("run")[0]["tmp"]
        assert tmp.startswith((str(target), str(target.resolve()))), tmp

    def test_a_relative_scratch_dir_starts_from_the_project_root(self, project):
        """ "A relative path starts from the project root.\""""
        (project.path("scratchy")).mkdir()
        project.write("pyproject.toml", '[tool.zest]\nscratch-dir = "scratchy"\n')
        project.zestfile(
            """
            from zest import Scratch
            from zest_testing import record

            def run(*, tmp: Scratch):
                record("run", tmp=str(tmp))
            """,
            dir="sub",
        )
        assert project.zest("run", cwd="sub").ok
        tmp = project.events("run")[0]["tmp"]
        root = str(project.path("scratchy"))
        assert tmp.startswith((root, os.path.realpath(root))), tmp
