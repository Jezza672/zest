"""Integration tests for docs/Zestfiles.md, `# Caching` through `## Tasks that don't always give the
same result`.

Each test or class docstring quotes the sentence(s) of the guide that it checks. A task body calls
`record(...)`, so `project.count(...)` shows how often it really ran: a restored or skipped task
records nothing.
"""

import re

import pytest

# Helpers ------------------------------------------------------------------------------------------


def _line(output: str, name: str, *, containing: str | None = None) -> str:
    """The first output line that mentions task `name` (and `containing`, if given)."""
    for line in output.splitlines():
        if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", line) and (containing is None or containing in line):
            return line
    raise AssertionError(f"no line for {name!r} containing {containing!r} in:\n{output}")


def _zf(project, source: str):
    """Write the Zestfile; `@ROOT@` stands for the project directory (task bodies use absolute paths)."""
    return project.zestfile(source.replace("@ROOT@", str(project.root)))


def _swap(source: str, old: str, new: str) -> str:
    """`source` with `old` replaced by `new`, checking that it really changes."""
    assert old in source, old
    return source.replace(old, new)


# What makes a task rerun ----------------------------------------------------------------------------


BUILD = """
    from pathlib import Path
    from zest import Out
    from zest_testing import record

    def build(*, out: Out) -> Path:
        record("build")
        # first comment
        path = out / "result.txt"
        path.write_text("one")
        return path
"""


class TestCodeChanges:
    """ "A cached task reruns only when one of these changes:
    - **Its code.** This is the function's body (ignoring comments, docstrings and formatting) and
    the Zestfile helpers it calls." """

    def _first(self, project, source=BUILD):
        _zf(project, source)
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_unchanged_code_does_not_rerun(self, project):
        """ "A cached task reruns only when one of these changes" """
        self._first(project)
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 1

    def test_body_edit_reruns(self, project):
        """ "This is the function's body" """
        self._first(project)
        _zf(project, _swap(BUILD, '"one"', '"two"'))
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2
        assert (project.out_dir("build") / "result.txt").read_text() == "two"

    def test_comment_edit_does_not_rerun(self, project):
        """ "(ignoring comments, docstrings and formatting)" - comments."""
        self._first(project)
        _zf(project, _swap(BUILD, "# first comment", "# a quite different comment\n        # and another"))
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 1

    def test_adding_a_docstring_does_not_rerun(self, project):
        """ "(ignoring comments, docstrings and formatting)" - adding a docstring."""
        self._first(project)
        _zf(project, _swap(BUILD, 'record("build")', '"""Build it."""\n        record("build")'))
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_editing_a_docstring_does_not_rerun(self, project):
        """ "(ignoring comments, docstrings and formatting)" - changing a docstring."""
        with_doc = _swap(BUILD, 'record("build")', '"""Build it."""\n        record("build")')
        self._first(project, with_doc)
        _zf(project, _swap(with_doc, "Build it.", "Build it, slowly and carefully."))
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_formatting_does_not_rerun(self, project):
        """ "(ignoring comments, docstrings and formatting)" - formatting."""
        self._first(project)
        reformatted = _swap(BUILD, 'path.write_text("one")', 'path.write_text(  "one"  )\n\n\n')
        reformatted = _swap(reformatted, 'path = out / "result.txt"', 'path = (out /\n            "result.txt")')
        _zf(project, reformatted)
        assert project.zest("build").ok
        assert project.count("build") == 1

    HELPER = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def _inner():
            return "one"

        def _label():
            # helper comment
            return _inner()

        def build(*, out: Out) -> Path:
            record("build")
            path = out / "result.txt"
            path.write_text(_label())
            return path
    """

    def test_editing_a_helper_it_calls_reruns(self, project):
        """ "and the Zestfile helpers it calls." """
        self._first(project, self.HELPER)
        _zf(project, _swap(self.HELPER, 'return "one"', 'return "two"'))
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2
        assert (project.out_dir("build") / "result.txt").read_text() == "two"

    def test_editing_a_helper_comment_does_not_rerun(self, project):
        """ "(ignoring comments, docstrings and formatting) and the Zestfile helpers it calls." """
        self._first(project, self.HELPER)
        _zf(project, _swap(self.HELPER, "# helper comment", "# changed helper comment"))
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_editing_an_unrelated_helper_does_not_rerun(self, project):
        """ "the Zestfile helpers it calls" - only the ones it calls."""
        source = self.HELPER + "\n    def _unrelated():\n        return 1\n"
        self._first(project, source)
        _zf(project, _swap(source, "return 1", "return 2"))
        assert project.zest("build").ok
        assert project.count("build") == 1


class TestVersionNumber:
    """ "Zest can't track every piece of Python a task might reach, so a task can also be given a
    version number, and changing it forces a rerun: `@cached(version=2)`." """

    SOURCE = """
        from pathlib import Path
        from zest import Out, cached
        from zest_testing import record

        @cached(version=1)
        def build(*, out: Out) -> Path:
            record("build")
            path = out / "result.txt"
            path.write_text("one")
            return path
    """

    def test_bumping_the_version_reruns(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("build").ok
        _zf(project, _swap(self.SOURCE, "version=1", "version=2"))
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2

    def test_same_version_does_not_rerun(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("build").ok
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_version_can_be_bumped_again(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("build").ok
        _zf(project, _swap(self.SOURCE, "version=1", "version=2"))
        assert project.zest("build").ok
        _zf(project, _swap(self.SOURCE, "version=1", "version=3"))
        assert project.zest("build").ok
        assert project.count("build") == 3


class TestParameterValues:
    """ "- **Its parameter values**, except for `Unkeyed` ones (see [Parameters that don't affect
    results](#parameters-that-dont-affect-results))." """

    SOURCE = """
        from pathlib import Path
        from zest import Out, Unkeyed
        from zest_testing import record

        def build(width: int = 8, jobs: Unkeyed[int] = 1, *, out: Out) -> Path:
            record("build", width=width, jobs=jobs)
            path = out / "result.txt"
            path.write_text(f"width {width}")
            return path
    """

    def test_same_values_do_not_rerun(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("build", "width=8").ok
        assert project.zest("build", "width=8").ok
        assert project.count("build") == 1

    def test_different_value_reruns(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("build", "width=8").ok
        r = project.zest("build", "width=16")
        assert r.ok, r
        assert project.count("build") == 2
        assert [e["width"] for e in project.events("build")] == [8, 16]

    def test_explicit_default_is_the_same_value(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("build").ok
        assert project.zest("build", "width=8").ok
        assert project.count("build") == 1

    def test_going_back_to_an_earlier_value_does_not_rerun(self, project):
        """Each parameterisation is cached on its own (see "Cache hits": the cache keeps results)."""
        _zf(project, self.SOURCE)
        assert project.zest("build", "width=8").ok
        assert project.zest("build", "width=16").ok
        assert project.zest("build", "width=8").ok
        assert project.count("build") == 2

    def test_unkeyed_value_change_does_not_rerun(self, project):
        """ "except for `Unkeyed` ones" """
        _zf(project, self.SOURCE)
        assert project.zest("build", "jobs=1").ok
        r = project.zest("build", "jobs=4")
        assert r.ok, r
        assert project.count("build") == 1


class TestPathContent:
    """ "- **The content of any `Path` it receives**, whether from a parameter, a source or a
    dependency." and "Zest treats a `Path` as "the content of this file is an input". A `str` is just
    a string, even if it happens to look like a path." """

    PARAM = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def build(cfg: Path = Path("cfg.txt"), *, out: Out) -> Path:
            record("build")
            path = out / "result.txt"
            path.write_text(cfg.read_text())
            return path
    """

    def _setup(self, project, source=PARAM):
        _zf(project, source)
        project.write("cfg.txt", "one\n")
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_path_parameter_content_change_reruns(self, project):
        """ "The content of any `Path` it receives, whether from a parameter" """
        self._setup(project)
        project.write("cfg.txt", "two\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2
        assert (project.out_dir("build") / "result.txt").read_text() == "two\n"

    def test_path_parameter_unchanged_content_does_not_rerun(self, project):
        """ "Zest treats a `Path` as "the content of this file is an input"" - it is the content, not
        the timestamp."""
        self._setup(project)
        project.write("cfg.txt", "one\n")  # rewritten with the same content
        assert project.zest("build").ok
        assert project.count("build") == 1

    def test_path_given_on_the_command_line(self, project):
        """ "The content of any `Path` it receives, whether from a parameter" """
        self._setup(project)
        project.write("other.txt", "one\n")
        assert project.zest("build", "cfg=other.txt").ok
        count = project.count("build")
        project.write("other.txt", "changed\n")
        assert project.zest("build", "cfg=other.txt").ok
        assert project.count("build") == count + 1

    def test_str_is_just_a_string(self, project):
        """ "A `str` is just a string, even if it happens to look like a path." """
        source = """
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def build(cfg: str = "cfg.txt", *, out: Out) -> Path:
                record("build")
                path = out / "result.txt"
                path.write_text(Path(cfg).read_text())
                return path
        """
        self._setup(project, source)
        project.write("cfg.txt", "two\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 1

    def test_path_from_a_source_content_change_reruns(self, project):
        """ "The content of any `Path` it receives, whether from a parameter, a source" """
        source = """
            from pathlib import Path
            from zest import Out, needs, source
            from zest_testing import record

            cfgs = source("cfg.txt")

            def build(cfgs=needs(cfgs), *, out: Out) -> Path:
                record("build")
                files = [cfgs] if isinstance(cfgs, Path) else list(cfgs)
                path = out / "result.txt"
                path.write_text("".join(Path(f).read_text() for f in files))
                return path
        """
        self._setup(project, source)
        assert project.zest("build").ok
        assert project.count("build") == 1
        project.write("cfg.txt", "two\n")
        r = project.zest("build")
        assert r.ok, r
        assert project.count("build") == 2

    def test_path_from_a_dependency_content_change_reruns(self, project):
        """ "The content of any `Path` it receives, whether from ... a dependency." A dependency's
        output file changes because its own input changed."""
        source = """
            from pathlib import Path
            from zest import Out, needs
            from zest_testing import record

            def gen(cfg: Path = Path("cfg.txt"), *, out: Out) -> Path:
                record("gen")
                path = out / "gen.txt"
                path.write_text(cfg.read_text())
                return path

            def use(g: Path = needs(gen), *, out: Out) -> Path:
                record("use")
                path = out / "use.txt"
                path.write_text(g.read_text().upper())
                return path
        """
        _zf(project, source)
        project.write("cfg.txt", "one\n")
        assert project.zest("use").ok
        project.write("cfg.txt", "two\n")
        r = project.zest("use")
        assert r.ok, r
        assert project.count("gen") == 2
        assert project.count("use") == 2
        assert (project.out_dir("use") / "use.txt").read_text() == "TWO\n"


class TestSourceAndDependencyResults:
    """ "- **The results of its sources and dependencies:** their return values and the content of
    their outputs." """

    def test_source_result_change_reruns(self, project):
        """ "The results of its sources" """
        source = """
            from pathlib import Path
            from zest import Out, needs, sh, source
            from zest_testing import record

            @source
            def tool_version() -> str:
                return sh("fake-tool version", quiet=True).out

            def build(version=needs(tool_version), *, out: Out) -> Path:
                record("build", version=version)
                path = out / "result.txt"
                path.write_text("built")
                return path
        """
        _zf(project, source)
        assert project.zest("build", env={"FAKE_TOOL_VERSION": "1.0"}).ok
        assert project.zest("build", env={"FAKE_TOOL_VERSION": "1.0"}).ok
        assert project.count("build") == 1
        r = project.zest("build", env={"FAKE_TOOL_VERSION": "2.0"})
        assert r.ok, r
        assert project.count("build") == 2

    def test_environment_variables_are_not_tracked(self, project):
        """ "Don't rely on environment variables such as `PATH`, which differ from machine to machine."
        Only what a source returns is an input, so a bare environment variable doesn't rerun a task."""
        # ASSUMPTION: the doc implies, but doesn't state, that environment variables the task reads
        # are not part of its inputs.
        source = """
            import os
            from pathlib import Path
            from zest import Out
            from zest_testing import record

            def build(*, out: Out) -> Path:
                record("build")
                path = out / "result.txt"
                path.write_text(os.environ.get("FAKE_TOOL_VERSION", ""))
                return path
        """
        _zf(project, source)
        assert project.zest("build", env={"FAKE_TOOL_VERSION": "1.0"}).ok
        assert project.zest("build", env={"FAKE_TOOL_VERSION": "2.0"}).ok
        assert project.count("build") == 1

    GEN = """
        from pathlib import Path
        from zest import Out, needs
        from zest_testing import record

        def gen(src: Path = Path("src.txt"), *, out: Out) -> str:
            record("gen")
            (out / "gen.txt").write_text("constant")
            return "ret-" + src.read_text().strip()

        def use(value=needs(gen), *, out: Out) -> Path:
            record("use", value=value)
            path = out / "use.txt"
            path.write_text("used " + value)
            return path
    """

    def test_dependency_return_value_change_reruns(self, project):
        """ "The results of its ... dependencies: their return values" - `gen`'s output stays the
        same, only its return value changes."""
        _zf(project, self.GEN)
        project.write("src.txt", "a\n")
        assert project.zest("use").ok
        project.write("src.txt", "b\n")
        r = project.zest("use")
        assert r.ok, r
        assert project.count("gen") == 2
        assert project.count("use") == 2
        assert project.events("use")[-1]["value"] == "ret-b"

    def test_dependency_output_content_change_reruns(self, project):
        """ "The results of its ... dependencies: ... the content of their outputs" - `gen`'s return
        value stays the same, only a file it wrote changes."""
        source = """
            from pathlib import Path
            from zest import Out, needs
            from zest_testing import record

            def gen(src: Path = Path("src.txt"), *, out: Out) -> str:
                record("gen")
                (out / "gen.txt").write_text(src.read_text())
                return "constant"

            def use(value=needs(gen), *, out: Out) -> Path:
                record("use")
                path = out / "use.txt"
                path.write_text("used " + value)
                return path
        """
        _zf(project, source)
        project.write("src.txt", "a\n")
        assert project.zest("use").ok
        project.write("src.txt", "b\n")
        r = project.zest("use")
        assert r.ok, r
        assert project.count("gen") == 2
        assert project.count("use") == 2

    def test_unchanged_dependency_does_not_rerun_dependant(self, project):
        _zf(project, self.GEN)
        project.write("src.txt", "a\n")
        assert project.zest("use").ok
        assert project.zest("use").ok
        assert project.count("gen") == 1
        assert project.count("use") == 1


class TestModifiedFileContent:
    """ "- **The content of the files it `@modifies`**, as described above." """

    SOURCE = """
        from pathlib import Path
        from zest import modifies
        from zest_testing import record

        @modifies("data.txt")
        def shout():
            record("shout")
            path = Path("@ROOT@/data.txt")
            path.write_text(path.read_text().upper())
    """

    def test_new_content_reruns(self, project):
        _zf(project, self.SOURCE)
        project.write("data.txt", "abc\n")
        assert project.zest("shout").ok
        assert project.count("shout") == 1
        project.write("data.txt", "xyz\n")
        r = project.zest("shout")
        assert r.ok, r
        assert project.count("shout") == 2
        assert project.read("data.txt") == "XYZ\n"

    def test_unchanged_content_does_not_rerun(self, project):
        """The files already match the *after* state of the same run."""
        _zf(project, self.SOURCE)
        project.write("data.txt", "abc\n")
        assert project.zest("shout").ok
        r = project.zest("shout")
        assert r.ok, r
        assert project.count("shout") == 1
        assert project.read("data.txt") == "ABC\n"


class TestEarlyCutoff:
    """ "A dependency counts by what it *produced*, not by what it was given. So if an edit, such as a
    changed comment, leaves a dependency's output unchanged, the tasks after it don't rerun." """

    SOURCE = """
        from pathlib import Path
        from zest import Out, needs
        from zest_testing import record

        def gen(*, out: Out) -> Path:
            record("gen")
            unused = 1
            path = out / "gen.txt"
            path.write_text("constant")
            return path

        def use(g: Path = needs(gen), *, out: Out) -> Path:
            record("use")
            path = out / "use.txt"
            path.write_text(g.read_text())
            return path
    """

    def test_dependency_reruns_but_dependant_does_not(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("use").ok
        _zf(project, _swap(self.SOURCE, "unused = 1", "unused = 2"))
        r = project.zest("use")
        assert r.ok, r
        assert project.count("gen") == 2
        assert project.count("use") == 1

    def test_dependant_reruns_when_the_output_does_change(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("use").ok
        _zf(project, _swap(self.SOURCE, 'write_text("constant")', 'write_text("different")'))
        r = project.zest("use")
        assert r.ok, r
        assert project.count("gen") == 2
        assert project.count("use") == 2
        assert (project.out_dir("use") / "use.txt").read_text() == "different"


class TestFingerprint:
    """ "A fingerprint function tells Zest which part of each file to compare: `def _strip_timestamps(path:
    Path) -> bytes`, used as `@cached(fingerprint=_strip_timestamps)`. Zest calls the function once for
    each output file and compares what it returns, instead of the file. The files themselves are still
    stored and restored unchanged." """

    SOURCE = """
        import uuid
        from pathlib import Path
        from zest import Out, cached, needs
        from zest_testing import record

        def _strip_timestamps(path: Path) -> bytes:
            record("fingerprint", name=path.name, is_path=isinstance(path, Path))
            lines = path.read_bytes().splitlines(keepends=True)
            return b"".join(line for line in lines if not line.startswith(b"stamp"))

        @cached(fingerprint=_strip_timestamps)
        def gen(*, out: Out) -> Path:
            record("gen")
            path = out / "gen.txt"
            path.write_text(f"stamp {uuid.uuid4()}\\nbody\\n")
            (out / "other.txt").write_text(f"stamp {uuid.uuid4()}\\nmore\\n")
            return path

        def use(g: Path = needs(gen), *, out: Out) -> Path:
            record("use")
            path = out / "use.txt"
            path.write_text(g.read_text().splitlines()[-1])
            return path
    """

    def test_varying_part_is_ignored(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("use").ok
        r = project.zest("use", "--rerun=gen")
        assert r.ok, r
        assert project.count("gen") == 2
        assert project.count("use") == 1

    def test_called_once_for_each_output_file_with_its_path(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("gen").ok
        calls = project.events("fingerprint")
        assert sorted(e["name"] for e in calls) == ["gen.txt", "other.txt"]
        assert all(e["is_path"] for e in calls)

    def test_without_a_fingerprint_a_timestamp_reruns_dependants(self, project):
        """The same task without `fingerprint=` - the contrast that shows why it is needed."""
        source = _swap(self.SOURCE, "@cached(fingerprint=_strip_timestamps)\n", "")
        _zf(project, source)
        assert project.zest("use").ok
        assert project.zest("use", "--rerun=gen").ok
        assert project.count("gen") == 2
        assert project.count("use") == 2

    def test_real_changes_still_rerun_dependants(self, project):
        _zf(project, self.SOURCE)
        assert project.zest("use").ok
        _zf(project, _swap(self.SOURCE, "body", "different body"))
        r = project.zest("use")
        assert r.ok, r
        assert project.count("use") == 2

    def test_files_are_stored_and_restored_unchanged(self, project):
        """The stripped part is still in the restored file."""
        _zf(project, self.SOURCE)
        assert project.zest("gen").ok
        out = project.out_dir("gen")
        original = (out / "gen.txt").read_text()
        assert original.startswith("stamp ")
        (out / "gen.txt").unlink()
        r = project.zest("gen")
        assert r.ok, r
        assert project.count("gen") == 1
        assert (out / "gen.txt").read_text() == original


# Which tasks are cached ------------------------------------------------------------------------------


class TestWhichTasksAreCached:
    """ "- A task that produces files is cached. That means it takes `out`, or uses `@creates` or
    `@modifies`." """

    def test_task_with_out_is_cached(self, project):
        _zf(
            project,
            """
            from zest import Out
            from zest_testing import record

            def gen(*, out: Out):
                record("gen")
                (out / "a.txt").write_text("a")
        """,
        )
        assert project.zest("gen").ok
        assert project.zest("gen").ok
        assert project.count("gen") == 1

    def test_task_with_creates_is_cached(self, project):
        _zf(
            project,
            """
            from pathlib import Path
            from zest import creates
            from zest_testing import record

            @creates("made.txt")
            def gen():
                record("gen")
                Path("@ROOT@/made.txt").write_text("a")
        """,
        )
        assert project.zest("gen").ok
        assert project.zest("gen").ok
        assert project.count("gen") == 1

    def test_task_with_modifies_is_cached(self, project):
        _zf(
            project,
            """
            from pathlib import Path
            from zest import modifies
            from zest_testing import record

            @modifies("data.txt")
            def gen():
                record("gen")
                p = Path("@ROOT@/data.txt")
                p.write_text(p.read_text() + "x")
        """,
        )
        project.write("data.txt", "a")
        assert project.zest("gen").ok
        assert project.zest("gen").ok
        assert project.count("gen") == 1
        assert project.read("data.txt") == "ax"

    def test_task_that_produces_nothing_runs_every_time(self, project):
        """ "A task that produces nothing runs every time." """
        _zf(
            project,
            """
            from zest import sh
            from zest_testing import record

            def hello():
                record("hello")
                print("hi")
        """,
        )
        assert project.zest("hello").ok
        assert project.zest("hello").ok
        assert project.zest("hello").ok
        assert project.count("hello") == 3


class TestCachedWithoutOutputs:
    """ "Mark it `@cached` if it is worth skipping when its inputs haven't changed, such as a lint or
    a long-running check. It is then skipped if it last succeeded with the same inputs." """

    SOURCE = """
        from pathlib import Path
        from zest import TaskFailed, cached
        from zest_testing import record

        @cached
        def lint(src: Path = Path("src.txt"), flag: str = "@ROOT@/flag.txt"):
            record("lint")
            if Path(flag).exists():
                raise TaskFailed("lint found problems")
    """

    def test_skipped_after_success_with_same_inputs(self, project):
        _zf(project, self.SOURCE)
        project.write("src.txt", "a\n")
        assert project.zest("lint").ok
        r = project.zest("lint")
        assert r.ok, r
        assert project.count("lint") == 1

    def test_runs_again_when_inputs_change(self, project):
        _zf(project, self.SOURCE)
        project.write("src.txt", "a\n")
        assert project.zest("lint").ok
        project.write("src.txt", "b\n")
        assert project.zest("lint").ok
        assert project.count("lint") == 2

    def test_not_skipped_after_a_failure(self, project):
        """ "It is then skipped if it last succeeded" - so not if it last failed."""
        _zf(project, self.SOURCE)
        project.write("src.txt", "a\n")
        project.write("flag.txt", "fail\n")
        r = project.zest("lint")
        assert not r.ok, r
        r = project.zest("lint")
        assert not r.ok, r
        assert project.count("lint") == 2

    def test_runs_after_failure_even_when_inputs_are_the_same(self, project):
        """The failure is not remembered as a result: once the cause is fixed, the same inputs run
        again and succeed, and only then is it skipped."""
        _zf(project, self.SOURCE)
        project.write("src.txt", "a\n")
        project.write("flag.txt", "fail\n")
        assert not project.zest("lint").ok
        project.path("flag.txt").unlink()
        assert project.zest("lint").ok
        assert project.count("lint") == 2
        assert project.zest("lint").ok
        assert project.count("lint") == 2

    def test_without_cached_the_same_task_runs_every_time(self, project):
        """The contrast: this is what `@cached` changes."""
        _zf(project, _swap(self.SOURCE, "@cached\n", ""))
        project.write("src.txt", "a\n")
        assert project.zest("lint").ok
        assert project.zest("lint").ok
        assert project.count("lint") == 2


class TestAlways:
    """ "- `@always` marks a task that isn't cached, even if it produces files. ... An
    `@always` task only reruns itself: the tasks that depend on it rerun only if its result changes." """

    def test_never_cached_even_with_out(self, project):
        """ "isn't cached, even if it produces files" """
        _zf(
            project,
            """
            from zest import Out, always
            from zest_testing import record

            @always
            def fetch(*, out: Out):
                record("fetch")
                (out / "a.txt").write_text("a")
        """,
        )
        assert project.zest("fetch").ok
        assert project.zest("fetch").ok
        assert project.count("fetch") == 2

    DEPENDANT = """
        from pathlib import Path
        from zest import Out, always, needs
        from zest_testing import record

        @always
        def stamp() -> str:
            record("stamp")
            return Path("@ROOT@/v.txt").read_text().strip()

        def use(v=needs(stamp), *, out: Out) -> Path:
            record("use", v=v)
            path = out / "use.txt"
            path.write_text("used " + v)
            return path
    """

    def test_dependants_do_not_rerun_if_its_result_is_the_same(self, project):
        """ "the tasks that depend on it rerun only if its result changes" - same result."""
        _zf(project, self.DEPENDANT)
        project.write("v.txt", "one\n")
        assert project.zest("use").ok
        r = project.zest("use")
        assert r.ok, r
        assert project.count("stamp") == 2
        assert project.count("use") == 1

    def test_dependants_rerun_if_its_result_changes(self, project):
        """ "the tasks that depend on it rerun only if its result changes" - changed result."""
        _zf(project, self.DEPENDANT)
        project.write("v.txt", "one\n")
        assert project.zest("use").ok
        project.write("v.txt", "two\n")
        r = project.zest("use")
        assert r.ok, r
        assert project.count("stamp") == 2
        assert project.count("use") == 2
        assert project.events("use")[-1]["v"] == "two"

    def test_always_task_itself_is_not_restored(self, project):
        """An `@always` task is never restored, so no restored line is printed for it."""
        _zf(project, self.DEPENDANT)
        project.write("v.txt", "one\n")
        assert project.zest("use").ok
        r = project.zest("use")
        assert r.ok, r
        assert project.count("stamp") == 2, "the @always task ran again"
        assert project.count("use") == 1, "while its dependant was restored"
        _line(r.output, "use", containing="restored")
        assert not any("stamp" in l and "restored" in l for l in r.output.splitlines()), r


class TestTaskListMarksCachedTasks:
    """ "The task list that `zest` prints marks which tasks are cached." """

    SOURCE = """
        from pathlib import Path
        from zest import Out, always, cached, creates, modifies
        from zest_testing import record

        def with_out(*, out: Out):
            \"\"\"Has an output directory.\"\"\"

        @creates("made.txt")
        def with_creates():
            \"\"\"Creates a file.\"\"\"

        @modifies("data.txt")
        def with_modifies():
            \"\"\"Modifies a file.\"\"\"

        @cached
        def lint():
            \"\"\"A cached check.\"\"\"

        def plain():
            \"\"\"Produces nothing.\"\"\"

        @always
        def fetch(*, out: Out):
            \"\"\"Never cached.\"\"\"
    """

    def _list(self, project):
        _zf(project, self.SOURCE)
        r = project.zest()
        assert r.ok, r
        # ASSUMPTION: the guide doesn't say how a cached task is marked. We assume the list has a
        # legend of the form `<marker> = cached`, and that the marker appears on each cached task's line.
        found = re.search(r"(\S+)\s*=\s*cached", r.output)
        assert found, r
        return r.output, found.group(1)

    @pytest.mark.parametrize("name", ["with_out", "with_creates", "with_modifies", "lint"])
    def test_cached_tasks_are_marked(self, project, name):
        output, marker = self._list(project)
        assert marker in _line(output, name), output

    @pytest.mark.parametrize("name", ["plain", "fetch"])
    def test_uncached_tasks_are_not_marked(self, project, name):
        output, marker = self._list(project)
        assert marker not in _line(output, name), output


# Cache hits ----------------------------------------------------------------------------------------


SYNTH = """
    from pathlib import Path
    from zest import Out, needs, sh
    from zest_testing import record

    def synth(top: str = "soc", width: int = 32, *, out: Out) -> Path:
        \"\"\"Synthesise `top`.\"\"\"
        record("synth", top=top, width=width)
        print("SYNTH-CHATTER-7731")
        sh(t"fake-tool write {out}/netlist.v {top}-{width}")
        return out / "netlist.v"

    def report(netlist: Path = needs(synth)):
        print("report sees", netlist.read_text())
"""


class TestCacheHits:
    """ "When Zest skips a task, it restores the task's outputs and return value and prints one line:
    synth (top=soc width=32)  restored — ran 3 days ago, saved 2h04m" """

    def _run_twice(self, project, *args):
        _zf(project, SYNTH)
        first = project.zest("synth", *args)
        assert first.ok, first
        second = project.zest("synth", *args)
        assert second.ok, second
        return first, second

    def test_prints_the_restored_line(self, project):
        _, second = self._run_twice(project, "top=soc", "width=32")
        assert project.count("synth") == 1
        line = _line(second.output, "synth", containing="restored")
        assert "top=soc" in line and "width=32" in line, line
        assert re.search(r"\bran\b.*\bago\b", line), line
        assert re.search(r"\bsaved\s+\S+", line), line

    def test_no_restored_line_on_the_first_run(self, project):
        first, _ = self._run_twice(project, "top=soc", "width=32")
        assert "SYNTH-CHATTER-7731" in first.output, "the first run must have run the task"
        assert "restored" not in first.output, first

    def test_restored_line_shows_the_parameter_values(self, project):
        _zf(project, SYNTH)
        assert project.zest("synth", "top=alu", "width=16").ok
        r = project.zest("synth", "top=alu", "width=16")
        line = _line(r.output, "synth", containing="restored")
        assert "top=alu" in line and "width=16" in line, line

    def test_restores_the_outputs(self, project):
        """ "it restores the task's outputs" """
        self._run_twice(project, "top=soc", "width=32")
        out = project.out_dir("synth", "top=soc", "width=32")
        (out / "netlist.v").unlink()
        r = project.zest("synth", "top=soc", "width=32")
        assert r.ok, r
        assert project.count("synth") == 1
        assert (out / "netlist.v").read_text() == "soc-32"

    def test_restores_the_return_value(self, project):
        """ "it restores the task's ... return value" - a dependant sees it although `synth` didn't run."""
        _zf(project, SYNTH)
        assert project.zest("report", "top=soc", "width=32").ok
        # `report` produces nothing, so it runs again; `synth` is restored.
        r = project.zest("report", "top=soc", "width=32")
        assert r.ok, r
        assert project.count("synth") == 1
        assert "report sees soc-32" in r.output

    def test_restored_task_output_is_not_shown_again(self, project):
        """ "A restored task doesn't run, so its output, including anything it printed, isn't shown again." """
        first, second = self._run_twice(project, "top=soc", "width=32")
        assert "SYNTH-CHATTER-7731" in first.output
        assert project.count("synth") == 1, "the second invocation restored rather than ran"
        assert "SYNTH-CHATTER-7731" not in second.output, second

    def test_log_shows_the_original_run_after_a_restore(self, project):
        """ "`zest synth top=soc width=32 --log` shows the full log of the original run." """
        self._run_twice(project, "top=soc", "width=32")
        r = project.zest("synth", "top=soc", "width=32", "--log")
        assert r.ok, r
        assert "SYNTH-CHATTER-7731" in r.output
        assert project.count("synth") == 1

    def test_log_shows_the_run_for_the_given_parameters(self, project):
        _zf(project, SYNTH)
        assert project.zest("synth", "top=soc", "width=32").ok
        assert project.zest("synth", "top=alu", "width=16").ok
        assert project.zest("synth", "top=soc", "width=32").ok
        r = project.zest("synth", "top=alu", "width=16", "--log")
        assert r.ok, r
        assert "SYNTH-CHATTER-7731" in r.output


class TestPlanAndWhy:
    """ "`--plan` and `--why` (see [Command line](#command-line)) show what would rerun and why,
    before anything runs." (Tested lightly; the flags are covered in full elsewhere.)"""

    CFG = """
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def build(cfg: Path = Path("cfg.txt"), *, out: Out) -> Path:
            record("build")
            path = out / "result.txt"
            path.write_text(cfg.read_text())
            return path
    """

    def test_plan_says_restored_for_a_cache_hit(self, project):
        _zf(project, self.CFG)
        project.write("cfg.txt", "one\n")
        assert project.zest("build").ok
        r = project.zest("build", "--plan")
        assert r.ok, r
        assert "restored" in _line(r.output, "build"), r
        assert project.count("build") == 1

    def test_plan_says_run_after_a_change_and_runs_nothing(self, project):
        _zf(project, self.CFG)
        project.write("cfg.txt", "one\n")
        assert project.zest("build").ok
        project.write("cfg.txt", "two\n")
        r = project.zest("build", "--plan")
        assert r.ok, r
        line = _line(r.output, "build")
        assert re.search(r"\brun\b", line) and "restored" not in line, r
        assert project.count("build") == 1

    def test_why_names_the_changed_file(self, project):
        """ "`--why` ... Explains why a task would rerun, naming the file ... that changed." """
        _zf(project, self.CFG)
        project.write("cfg.txt", "one\n")
        assert project.zest("build").ok
        project.write("cfg.txt", "two\n")
        r = project.zest("build", "--why")
        assert r.ok, r
        assert "cfg.txt" in r.output
        assert project.count("build") == 1

    def test_why_names_changed_code(self, project):
        """ "naming the file, parameter, dependency or code that changed" """
        # ASSUMPTION: for a code change the explanation uses the word "code" or "body".
        _zf(project, self.CFG)
        project.write("cfg.txt", "one\n")
        assert project.zest("build").ok
        _zf(project, _swap(self.CFG, 'record("build")', 'record("build")\n            x = 1'))
        r = project.zest("build", "--why")
        assert r.ok, r
        assert re.search(r"\b(code|body)\b", r.output, re.IGNORECASE), r
        assert project.count("build") == 1


# Separate the work from the judgement ---------------------------------------------------------------


class TestSeparateTheWorkFromTheJudgement:
    """ "A failing check then takes seconds to re-evaluate, and the expensive task doesn't rerun just
    to reproduce the same failure." """

    SOURCE = """
        from pathlib import Path
        from zest import Out, TaskFailed, needs
        from zest_testing import record

        def synth(*, out: Out) -> Path:
            \"\"\"The expensive work.\"\"\"
            record("synth")
            (out / "timing.rpt").write_text("worst slack -1\\n")
            (out / "netlist.v").write_text("netlist\\n")
            return out / "netlist.v"

        def _worst_slack(report: Path, flag: str = "@ROOT@/good.flag") -> int:
            return 1 if Path(flag).exists() else int(report.read_text().split()[-1])

        def check_timing(netlist=needs(synth)):
            \"\"\"Fail if the synthesised design misses its timing target.\"\"\"
            record("check_timing")
            if _worst_slack(netlist.parent / "timing.rpt") < 0:
                raise TaskFailed("timing target not met")
    """

    def test_failing_check_does_not_rerun_the_expensive_task(self, project):
        _zf(project, self.SOURCE)
        r = project.zest("check_timing")
        assert not r.ok, r
        assert "timing target not met" in r.output
        r = project.zest("check_timing")
        assert not r.ok, r
        assert "timing target not met" in r.output
        assert project.count("synth") == 1
        assert project.count("check_timing") == 2

    def test_check_passes_after_the_cause_is_fixed_without_rerunning_synth(self, project):
        _zf(project, self.SOURCE)
        assert not project.zest("check_timing").ok
        project.write("good.flag", "x")
        r = project.zest("check_timing")
        assert r.ok, r
        assert project.count("synth") == 1
        assert project.count("check_timing") == 2

    def test_expensive_task_succeeds_when_the_check_fails(self, project):
        """ "The expensive task succeeds whenever its tool ran, and its result is cached." """
        _zf(project, self.SOURCE)
        assert not project.zest("check_timing").ok
        r = project.zest("synth")
        assert r.ok, r
        assert project.count("synth") == 1


# Tasks that don't always give the same result --------------------------------------------------------


class TestNondeterministicTasks:
    """ "The cache keeps one valid result and returns it every time, which makes results reproducible.
    If you want a different result, make whatever varies, such as a seed, a parameter." """

    SOURCE = """
        import uuid
        from pathlib import Path
        from zest import Out, needs
        from zest_testing import record

        def roll(seed: int = 0, *, out: Out) -> str:
            record("roll", seed=seed)
            token = uuid.uuid4().hex
            (out / "roll.txt").write_text(token)
            return token

        def show(token=needs(roll)):
            print("TOKEN", token)
    """

    @staticmethod
    def _token(r) -> str:
        found = re.search(r"TOKEN (\w+)", r.output)
        assert found, r
        return found.group(1)

    def test_same_result_every_time(self, project):
        _zf(project, self.SOURCE)
        tokens = []
        for _ in range(3):
            r = project.zest("show")
            assert r.ok, r
            tokens.append(self._token(r))
        assert project.count("roll") == 1
        assert len(set(tokens)) == 1
        assert (project.out_dir("roll") / "roll.txt").read_text() == tokens[0]

    def test_a_parameter_gives_a_different_result(self, project):
        """ "If you want a different result, make whatever varies, such as a seed, a parameter." """
        _zf(project, self.SOURCE)
        a = self._token(project.zest("show", "seed=1"))
        b = self._token(project.zest("show", "seed=2"))
        assert a != b
        assert self._token(project.zest("show", "seed=1")) == a
        assert self._token(project.zest("show", "seed=2")) == b
        assert project.count("roll") == 2
