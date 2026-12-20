"""Integration tests for docs/Zestfiles.md, `## Where the cache lives`.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import shutil
import subprocess
from pathlib import Path

BUILD = """
    from pathlib import Path
    from zest import Out
    from zest_testing import record

    def build(*, out: Out) -> Path:
        record("build")
        (out / "r.txt").write_text("built")
        return out / "r.txt"
"""

PYPROJECT = "[project]\nname = 'p'\n"


def _git_init(path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)


def _build_twice(project, cwd=None) -> None:
    assert project.zest("build", cwd=cwd).ok
    assert project.zest("build", cwd=cwd).ok
    assert project.count("build") == 1, "the second invocation should have restored the task"


class TestProjectRoot:
    """ "Each project has its own cache, in `.zest/` at the project root. The project root is the nearest
    directory that contains a `pyproject.toml`, looking from the Zestfile's own directory upwards. If
    there isn't one, it is the root of the git repository, and failing that, the Zestfile's own
    directory." """

    def test_nearest_pyproject_toml(self, project):
        project.write("pyproject.toml", PYPROJECT)
        project.write("hw/pyproject.toml", PYPROJECT)
        project.zestfile(BUILD, dir="hw/blocks")
        _build_twice(project, cwd="hw/blocks")
        assert project.path("hw/.zest").is_dir()
        assert not project.path(".zest").exists()
        assert not project.path("hw/blocks/.zest").exists()

    def test_pyproject_toml_above_the_zestfile(self, project):
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile(BUILD, dir="hw/blocks")
        _build_twice(project, cwd="hw/blocks")
        assert project.path(".zest").is_dir()
        assert not project.path("hw/blocks/.zest").exists()

    def test_pyproject_toml_beats_the_git_root(self, project):
        _git_init(project.root)
        project.write("hw/pyproject.toml", PYPROJECT)
        project.zestfile(BUILD, dir="hw/blocks")
        _build_twice(project, cwd="hw/blocks")
        assert project.path("hw/.zest").is_dir()
        assert not project.path(".zest").exists()

    def test_git_root_without_a_pyproject_toml(self, project):
        _git_init(project.root)
        project.zestfile(BUILD, dir="hw/blocks")
        _build_twice(project, cwd="hw/blocks")
        assert project.path(".zest").is_dir()
        assert not project.path("hw/blocks/.zest").exists()

    def test_the_zestfiles_own_directory_otherwise(self, project):
        project.zestfile(BUILD, dir="hw/blocks")
        _build_twice(project, cwd="hw/blocks")
        assert project.path("hw/blocks/.zest").is_dir()

    def test_included_zestfiles_use_the_invoked_projects_cache(self, project):
        """ "Tasks from included Zestfiles use the cache of the project you ran `zest` in." """
        project.write("pyproject.toml", PYPROJECT)
        project.write("lib/pyproject.toml", PYPROJECT)
        project.zestfile("""
            from zest import include

            lib = include("lib")
        """)
        project.zestfile(BUILD, dir="lib")
        assert project.zest("lib.build").ok
        assert project.zest("lib.build").ok
        assert project.count("build") == 1
        assert project.path(".zest").is_dir()
        assert not project.path("lib/.zest").exists()


class TestCacheDirectoryContents:
    """ "Zest puts a `.gitignore` inside `.zest/`, so the cache isn't committed. It also marks the folder
    so that backup tools skip it, with a `CACHEDIR.TAG` file" """

    def test_gitignore_and_cachedir_tag(self, project):
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile(BUILD)
        assert project.zest("build").ok
        assert (project.path(".zest") / ".gitignore").is_file()
        assert (project.path(".zest") / "CACHEDIR.TAG").is_file()

    def test_git_does_not_see_the_cache(self, project):
        _git_init(project.root)
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile(BUILD)
        assert project.zest("build").ok
        status = subprocess.run(
            ["git", "status", "--porcelain", "-uall"], cwd=project.root, capture_output=True, text=True, check=True
        )
        assert "Zestfile.py" in status.stdout, "git status must have shown the untracked files"
        assert ".zest" not in status.stdout


class TestClearingAndMoving:
    """ "Deleting `.zest/` clears the cache, including the run history that `--why` and `--log` use. Your
    outputs in `zest-out/` are untouched." and "Cache entries belong to a task's full path. Outputs can
    contain absolute paths, so a project that is moved or copied starts with an empty cache, and two
    checkouts of a project don't share results." """

    def test_deleting_the_cache_directory_clears_the_cache(self, project):
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile(BUILD)
        assert project.zest("build").ok
        out = project.out_dir("build")
        shutil.rmtree(project.path(".zest"))
        assert (out / "r.txt").read_text() == "built", "outputs are untouched"
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2

    def test_run_history_goes_with_the_cache(self, project):
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile("""
            from pathlib import Path
            from zest import Out

            def build(*, out: Out) -> Path:
                print("BUILD-LOG-77")
                (out / "r.txt").write_text("built")
                return out / "r.txt"
        """)
        assert project.zest("build").ok
        assert "BUILD-LOG-77" in project.zest("build", "--log").output
        shutil.rmtree(project.path(".zest"))
        r = project.zest("build", "--log")
        assert "BUILD-LOG-77" not in r.output

    def test_a_copied_project_starts_with_an_empty_cache(self, project, tmp_path):
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile(BUILD)
        assert project.zest("build").ok
        copy = tmp_path / "copy"
        shutil.copytree(project.root, copy)
        r = project.zest("build", cwd=copy)
        assert r.ok, r
        assert project.count("build") == 2, "the copy ran the task again"
        assert (project.out_dir("build") / "r.txt").exists()
        again = project.zest("build")
        assert again.ok, again
        assert project.count("build") == 2, "the original's cache is still good"

    def test_a_moved_project_starts_with_an_empty_cache(self, project, tmp_path):
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile(BUILD)
        assert project.zest("build").ok
        moved = tmp_path / "moved"
        shutil.move(str(project.root), str(moved))
        r = project.zest("build", cwd=moved)
        assert r.ok, r
        assert project.count("build") == 2


class TestSharedByInvocations:
    """ "Several `zest` invocations can share the cache at once, including jobs on a compute farm. If
    another invocation finishes a task first, it is restored instead of run again." """

    def test_task_finished_by_another_running_invocation_is_restored(self, project):
        project.write("pyproject.toml", PYPROJECT)
        project.zestfile(
            """
            from pathlib import Path
            from zest import Out, needs
            from zest_testing import record, wait_for_file

            RELEASE = "@ROOT@/release"

            def quick(*, out: Out) -> Path:
                record("quick")
                (out / "q.txt").write_text("q")
                return out / "q.txt"

            def slow(q=needs(quick)):
                record("slow.started")
                wait_for_file(RELEASE)
        """.replace("@ROOT@", str(project.root))
        )
        first = project.start("slow")
        try:
            project.wait_for_event("slow.started")
            r = project.zest("quick")
            assert r.ok, r
            assert project.count("quick") == 1, "the second invocation restored what the first finished"
        finally:
            project.path("release").write_text("go")
        done = first.wait()
        assert done.ok, done

    def test_a_second_invocation_restores_an_output_that_is_gone(self, project):
        project.zestfile(
            """
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def quick(*, out: Out) -> Path:
                record("quick")
                (out / "q.txt").write_text("q")
                return out / "q.txt"
        """
        )
        assert project.zest("quick").ok
        output = project.out_dir("quick") / "q.txt"
        output.unlink()
        r = project.zest("quick")
        assert r.ok, r
        assert project.count("quick") == 1, "the second invocation restored what the first finished"
        assert output.read_text() == "q"
