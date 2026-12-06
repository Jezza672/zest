"""Integration tests for docs/Zestfiles.md, section `## @modifies`.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import re

# A task that edits files in place and is *not* idempotent: each run appends another block, so
# whether it ran (and how often its change was applied) shows in the files.
INSERT_ZESTFILE = """
    from pathlib import Path
    from zest import modifies
    from zest_testing import record

    _HERE = Path(__file__).parent

    @modifies("rtl/**/*.sv")
    def insert_block(tag: str = "A"):
        \"\"\"Insert a block into every RTL file.\"\"\"
        record("insert_block", tag=tag)
        for f in sorted((_HERE / "rtl").rglob("*.sv")):
            f.write_text(f.read_text() + f"// block {tag}\\n")
"""

ORIGINAL = "module a;\n"
AFTER_A = "module a;\n// block A\n"


def _setup(project, zestfile=INSERT_ZESTFILE):
    project.zestfile(zestfile)
    project.write("rtl/a.sv", ORIGINAL)


def _warned(r) -> bool:
    """ "Warnings go to stderr, start with `warning:`" """
    return re.search(r"^warning:", r.err, re.MULTILINE) is not None


def test_doc_example_formatter_edits_in_place(project):
    """ "Use `@modifies` for a task that edits files in place, such as a formatter":
    @modifies("rtl/**/*.sv") def fmt(): sh("formatter --in-place rtl")"""
    project.zestfile("""
        from zest import modifies, sh
        from zest_testing import record

        @modifies("rtl/**/*.sv")
        def fmt():
            \"\"\"Format all RTL in place.\"\"\"
            record("fmt")
            sh("fake-tool append rtl/a.sv formatted")
    """)
    project.write("rtl/a.sv", ORIGINAL)
    r = project.zest("fmt")
    assert r.ok, r
    assert project.count("fmt") == 1
    assert project.read("rtl/a.sv") == "module a;\nformatted\n"


def test_first_request_runs(project):
    """ "Otherwise the task runs." - nothing has been recorded yet."""
    _setup(project)
    r = project.zest("insert_block")
    assert r.ok, r
    assert project.count("insert_block") == 1
    assert project.read("rtl/a.sv") == AFTER_A


class TestRestoresAfterStateFromRecordedBefore:
    """ "Each time the task runs, Zest records the content of the matching files before and after, as one set."
    "If the files match a recorded *before* state, and the task's other inputs are unchanged, Zest
    restores the matching *after* state instead of running the task." """

    def test_reverted_file_gets_the_after_state_without_running(self, project):
        _setup(project)
        assert project.zest("insert_block").ok
        project.write("rtl/a.sv", ORIGINAL)  # e.g. a `git checkout` of the file
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 1
        assert project.read("rtl/a.sv") == AFTER_A

    def test_any_recorded_before_state_matches(self, project):
        """ "a recorded *before* state" - every run records one, not only the latest."""
        _setup(project)
        assert project.zest("insert_block").ok
        project.write("rtl/a.sv", "module b;\n")
        assert project.zest("insert_block").ok
        assert project.count("insert_block") == 2
        assert project.read("rtl/a.sv") == "module b;\n// block A\n"

        project.write("rtl/a.sv", ORIGINAL)
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.read("rtl/a.sv") == AFTER_A

        project.write("rtl/a.sv", "module b;\n")
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.read("rtl/a.sv") == "module b;\n// block A\n"
        assert project.count("insert_block") == 2

    def test_matching_state_across_several_files(self, project):
        """ "the modified files" - the state covers every file the pattern matches, in subdirectories too."""
        _setup(project)
        project.write("rtl/sub/b.sv", "module b;\n")
        assert project.zest("insert_block").ok
        project.write("rtl/a.sv", ORIGINAL)
        project.write("rtl/sub/b.sv", "module b;\n")
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 1
        assert project.read("rtl/a.sv") == AFTER_A
        assert project.read("rtl/sub/b.sv") == "module b;\n// block A\n"

    def test_runs_when_other_inputs_changed(self, project):
        """ "and the task's other inputs are unchanged" - a different parameter value is a different input."""
        _setup(project)
        assert project.zest("insert_block", "tag=A").ok
        project.write("rtl/a.sv", ORIGINAL)
        r = project.zest("insert_block", "tag=B")
        assert r.ok, r
        assert project.count("insert_block") == 2
        assert project.read("rtl/a.sv") == "module a;\n// block B\n"


class TestPartlyReverted:
    """ "If some of the files match that run's *before* state and the rest its *after* state, for
    example because you reverted one file, Zest restores the *after* state of the reverted ones." """

    def test_reverted_file_is_completed_to_the_after_state(self, project):
        _setup(project)
        project.write("rtl/b.sv", "module b;\n")
        assert project.zest("insert_block").ok
        project.write("rtl/a.sv", ORIGINAL)  # reverted; b.sv still has its after state
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 1, "restored, not run again"
        assert project.read("rtl/a.sv") == AFTER_A
        assert project.read("rtl/b.sv") == "module b;\n// block A\n"

    def test_the_other_files_are_left_as_they_are(self, project):
        _setup(project)
        project.write("rtl/b.sv", "module b;\n")
        assert project.zest("insert_block").ok
        project.write("rtl/b.sv", "module b;\n")  # b reverted instead
        assert project.zest("insert_block").ok
        assert project.count("insert_block") == 1
        assert project.read("rtl/a.sv") == AFTER_A, "not applied a second time"
        assert project.read("rtl/b.sv") == "module b;\n// block A\n"


class TestSkipsWhenAlreadyApplied:
    """ "If the files match the *after* state of that same run, the change has already been
    applied, so the task is skipped." """

    def test_requesting_again_skips(self, project):
        _setup(project)
        assert project.zest("insert_block").ok
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 1
        assert project.read("rtl/a.sv") == AFTER_A

    def test_after_state_of_a_different_run_does_not_skip(self, project):
        """ "the *after* state of that same run" """
        # ASSUMPTION: "that same run" means a recorded run with the same other inputs. The file
        # matches the after state of the tag=A run, but tag=B has never run on it, so it runs.
        _setup(project)
        assert project.zest("insert_block", "tag=A").ok
        r = project.zest("insert_block", "tag=B")
        assert r.ok, r
        assert project.count("insert_block") == 2
        assert project.read("rtl/a.sv") == "module a;\n// block A\n// block B\n"


class TestOtherwiseRuns:
    """ "Otherwise the task runs. In particular, it always runs on file content Zest hasn't seen before." """

    def test_runs_on_content_not_seen_before(self, project):
        _setup(project)
        assert project.zest("insert_block").ok
        project.write("rtl/a.sv", "module c;\n")
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 2
        assert project.read("rtl/a.sv") == "module c;\n// block A\n"

    def test_edit_after_the_change_is_new_content(self, project):
        """ "it always runs on file content Zest hasn't seen before" - including your edit on top of
        the task's change."""
        _setup(project)
        assert project.zest("insert_block").ok
        project.write("rtl/a.sv", AFTER_A + "// my edit\n")
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 2
        assert project.read("rtl/a.sv") == AFTER_A + "// my edit\n// block A\n"

    def test_new_file_matching_the_pattern_is_new_content(self, project):
        """ "rtl/**/*.sv" - a new file in a subdirectory changes the modified files' content."""
        _setup(project)
        assert project.zest("insert_block").ok
        project.write("rtl/sub/new.sv", "module n;\n")
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 2

    def test_files_outside_the_pattern_are_not_part_of_the_state(self, project):
        """ "Zest records the content of the matching files ... as one set" - only files the pattern matches."""
        _setup(project)
        assert project.zest("insert_block").ok
        project.write("rtl/notes.txt", "notes\n")
        project.write("docs/a.sv", "module elsewhere;\n")
        r = project.zest("insert_block")
        assert r.ok, r
        assert project.count("insert_block") == 1


def test_change_applied_at_most_once_per_file_state(project):
    """ "Each change, therefore, is applied at most once per file state. That makes edits like "insert
    this block" safe to request again and again." """
    _setup(project)
    for _ in range(3):
        r = project.zest("insert_block")
        assert r.ok, r
    assert project.read("rtl/a.sv") == AFTER_A
    project.write("rtl/a.sv", ORIGINAL)
    for _ in range(2):
        r = project.zest("insert_block")
        assert r.ok, r
    assert project.read("rtl/a.sv") == AFTER_A
    assert project.count("insert_block") == 1


class TestAlwaysAppliesEveryTime:
    """ "A task that should apply again every time it's run, such as bumping a version number, should be
    `@always`." """

    @staticmethod
    def _zestfile(always: bool) -> str:
        return f"""
            from pathlib import Path
            from zest import always, modifies
            from zest_testing import record

            _HERE = Path(__file__).parent

            {"@always" if always else ""}
            @modifies("VERSION")
            def bump():
                \"\"\"Bump the version number.\"\"\"
                record("bump")
                version = _HERE / "VERSION"
                version.write_text(str(int(version.read_text()) + 1) + "\\n")
        """

    def test_always_applies_on_every_request(self, project):
        project.zestfile(self._zestfile(always=True))
        project.write("VERSION", "1\n")
        for _ in range(3):
            r = project.zest("bump")
            assert r.ok, r
        assert project.count("bump") == 3
        assert project.read("VERSION") == "4\n"

    def test_always_runs_even_on_a_recorded_before_state(self, project):
        project.zestfile(self._zestfile(always=True))
        project.write("VERSION", "1\n")
        assert project.zest("bump").ok
        project.write("VERSION", "1\n")
        r = project.zest("bump")
        assert r.ok, r
        assert project.count("bump") == 2
        assert project.read("VERSION") == "2\n"

    def test_without_always_the_bump_is_applied_once(self, project):
        """Contrast: without `@always`, "the change has already been applied, so the task is skipped"."""
        project.zestfile(self._zestfile(always=False))
        project.write("VERSION", "1\n")
        assert project.zest("bump").ok
        r = project.zest("bump")
        assert r.ok, r
        assert project.count("bump") == 1
        assert project.read("VERSION") == "2\n"


class TestModifiesConflicts:
    """ "two `@modifies` tasks would change the same files" is an error before anything runs."""

    def test_overlapping_patterns_are_an_error(self, project):
        project.zestfile("""
            from zest import modifies
            from zest_testing import record

            @modifies("rtl/*.sv")
            def fmt():
                record("fmt")

            @modifies("rtl/a.sv")
            def lint_fix():
                record("lint_fix")
        """)
        project.write("rtl/a.sv", ORIGINAL)
        r = project.zest("fmt", "lint_fix")
        assert not r.ok, r
        assert project.count("fmt") == 0 and project.count("lint_fix") == 0

    def test_disjoint_patterns_are_fine(self, project):
        project.zestfile("""
            from zest import modifies
            from zest_testing import record

            @modifies("rtl/*.sv")
            def fmt():
                record("fmt")

            @modifies("docs/*.md")
            def fmt_docs():
                record("fmt_docs")
        """)
        project.write("rtl/a.sv", ORIGINAL)
        project.write("docs/a.md", "x\n")
        r = project.zest("fmt", "fmt_docs")
        assert r.ok, r
        assert project.count("fmt") == 1 and project.count("fmt_docs") == 1


class TestForcedRerun:
    """ "If you force a rerun of a `@modifies` task with `--rerun`, and Zest sees the files change again,
    it warns that running the task twice isn't the same as running it once." """

    def test_warns_when_the_file_changes_again(self, project):
        # ASSUMPTION: the warning names the task. It is only a warning, so the invocation still succeeds.
        _setup(project)
        assert project.zest("insert_block").ok
        r = project.zest("insert_block", "--rerun")
        assert r.ok, r
        assert project.count("insert_block") == 2
        assert project.read("rtl/a.sv") == "module a;\n// block A\n// block A\n"
        assert _warned(r), r
        assert "insert_block" in r.output

    def test_no_warning_when_the_file_does_not_change_again(self, project):
        """ "and Zest sees the file change again" - an idempotent formatter doesn't change it again."""
        project.zestfile("""
            from pathlib import Path
            from zest import modifies
            from zest_testing import record

            _HERE = Path(__file__).parent

            @modifies("rtl/**/*.sv")
            def fmt():
                \"\"\"Format all RTL in place.\"\"\"
                record("fmt")
                for f in sorted((_HERE / "rtl").rglob("*.sv")):
                    f.write_text(f.read_text().upper())
        """)
        project.write("rtl/a.sv", ORIGINAL)
        assert project.zest("fmt").ok
        r = project.zest("fmt", "--rerun")
        assert r.ok, r
        assert project.count("fmt") == 2
        assert project.read("rtl/a.sv") == "MODULE A;\n"
        assert not _warned(r), r
