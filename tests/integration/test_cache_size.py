"""Integration tests for docs/Zestfiles.md, `## Cache size`.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import re
from pathlib import Path
from typing import ClassVar

LOCAL = """
    from pathlib import Path
    from zest import Out, cached
    from zest_testing import record

    @cached(local=["waves/**"])
    def sim(*, out: Out) -> Path:
        record("sim")
        print("SIM-LOG-5521")
        (out / "waves").mkdir()
        (out / "waves" / "big.vcd").write_text("W" * 2_000_000)
        (out / "report.txt").write_text("passed")
        return out / "report.txt"
"""


def _tree_size(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


class TestLocalOutputs:
    """ "`@cached(local=["waves/**"])` keeps the matching outputs in the output directory but doesn't
    copy them into the cache. A cache hit then needs the local copy to still be intact; if it
    isn't, the task reruns. Use this for very large outputs that are cheaper to regenerate than to
    store." """

    def test_hit_when_the_local_copy_is_intact(self, project):
        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        r = project.zest("sim")
        assert r.ok, r
        assert project.count("sim") == 1

    def test_keeps_the_matching_outputs_in_the_output_directory(self, project):
        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        out = project.out_dir("sim")
        assert (out / "waves" / "big.vcd").stat().st_size == 2_000_000
        assert (out / "report.txt").read_text() == "passed"

    def test_reruns_when_the_local_copy_is_missing(self, project):
        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        out = project.out_dir("sim")
        (out / "waves" / "big.vcd").unlink()
        r = project.zest("sim")
        assert r.ok, r
        assert project.count("sim") == 2
        assert (out / "waves" / "big.vcd").stat().st_size == 2_000_000

    def test_reruns_when_the_output_directory_is_gone(self, project):
        import shutil

        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        shutil.rmtree(project.out_dir("sim"))
        assert project.zest("sim").ok
        assert project.count("sim") == 2

    def test_reruns_when_the_local_copy_was_changed(self, project):
        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        (project.out_dir("sim") / "waves" / "big.vcd").write_text("tampered")
        assert project.zest("sim").ok
        assert project.count("sim") == 2

    def test_other_outputs_are_still_restored_from_the_cache(self, project):
        """ "keeps the matching outputs in the output directory but doesn't copy them" - only the matching ones."""
        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        out = project.out_dir("sim")
        (out / "report.txt").unlink()
        assert project.zest("sim").ok
        assert project.count("sim") == 1
        assert (out / "report.txt").read_text() == "passed"

    def test_local_outputs_are_not_copied_into_the_cache(self, project):
        """ "doesn't copy them into the cache" """
        # The cache lives in .zest/ at the project root (Zestfiles.md), so its size on disk
        # shows what was copied in.
        cache = project.path(".zest")
        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        assert project.count("sim") == 1
        assert (project.out_dir("sim") / "waves" / "big.vcd").stat().st_size == 2_000_000
        assert _tree_size(cache) < 1_000_000

    def test_without_local_the_outputs_are_copied_into_the_cache(self, project):
        """The contrast that makes the previous test meaningful."""
        cache = project.path(".zest")
        project.zestfile(LOCAL.replace('@cached(local=["waves/**"])', "@cached"))
        assert project.zest("sim").ok
        assert _tree_size(cache) >= 2_000_000

    def test_a_pattern_that_matches_no_output_file_gives_a_warning(self, project):
        """A mistyped pattern would store the outputs in the cache without a sign, so Zest warns about it."""
        project.zestfile(LOCAL.replace('local=["waves/**"]', 'local=["wave/**"]'))
        r = project.zest("sim")
        assert r.ok, r
        assert "warning:" in r.err and "wave/**" in r.err, r

    def test_a_pattern_that_matches_gives_no_warning(self, project):
        project.zestfile(LOCAL)
        r = project.zest("sim")
        assert r.ok, r
        assert "warning:" not in r.err, r

    def test_log_is_still_available(self, project):
        project.zestfile(LOCAL)
        assert project.zest("sim").ok
        r = project.zest("sim", "--log")
        assert r.ok, r
        assert "SIM-LOG-5521" in r.output
        assert project.count("sim") == 1, "--log shows the earlier log; it doesn't run the task again"


class TestCacheFlag:
    """ "`zest --cache` shows, for each task, how much space its cache entries use and how much time
    they have saved." """

    ZESTFILE = """
        import time
        from pathlib import Path
        from zest import Out
        from zest_testing import record

        def alpha(*, out: Out):
            record("alpha")
            time.sleep(0.2)
            (out / "a.bin").write_text("a" * 50_000)

        def beta(*, out: Out):
            record("beta")
            (out / "b.bin").write_text("b" * 5_000)
    """

    SIZE = r"\d+(\.\d+)?\s*(B|KB|KiB|MB|MiB|GB|GiB|K|M|G)\b"
    TIME = r"\d+(\.\d+)?\s*(ms|s|m|h|d)|\d+h\d+m"

    def _setup(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("alpha", "beta").ok
        assert project.zest("alpha", "beta").ok  # hits, so time is saved
        assert project.count("alpha") == 1

    def test_shows_each_task(self, project):
        self._setup(project)
        r = project.zest("--cache")
        assert r.ok, r
        for name in ["alpha", "beta"]:
            assert re.search(rf"\b{name}\b", r.output), r

    def test_shows_the_space_each_task_uses(self, project):
        self._setup(project)
        r = project.zest("--cache")
        for name in ["alpha", "beta"]:
            line = next(l for l in r.output.splitlines() if re.search(rf"\b{name}\b", l))
            assert re.search(self.SIZE, line), line

    def test_shows_the_time_each_task_has_saved(self, project):
        self._setup(project)
        r = project.zest("--cache")
        for name in ["alpha", "beta"]:
            line = next(l for l in r.output.splitlines() if re.search(rf"\b{name}\b", l))
            assert re.search(self.TIME, line), line

    def test_does_not_run_any_task(self, project):
        self._setup(project)
        assert project.zest("--cache").ok
        assert project.count("alpha") == 1 and project.count("beta") == 1

    def test_the_time_saved_is_what_the_task_took_to_run(self, project):
        """alpha sleeps for 0.2 seconds, so a hit saves at least that, and beta saves almost nothing."""
        self._setup(project)
        r = project.zest("--cache")
        line = next(l for l in r.output.splitlines() if re.search(r"\balpha\b", l))
        assert re.search(r"saved 0\.[2-9]s", line), line

    def test_running_a_task_again_with_rerun_leaves_one_entry_of_the_same_size(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("alpha").ok
        once = project.zest("--cache").out
        assert project.zest("--rerun", "alpha").ok
        assert project.zest("--rerun", "alpha").ok
        again = project.zest("--cache").out
        assert project.count("alpha") == 3
        line = next(l for l in again.splitlines() if re.search(r"\balpha\b", l))
        assert "1 entry" in line, line
        was = next(l for l in once.splitlines() if re.search(r"\balpha\b", l))
        size_now, size_was = re.search(self.SIZE, line), re.search(self.SIZE, was)
        assert size_now and size_was and size_now.group() == size_was.group(), "the entry is charged once"

    def test_clear_goes_with_cache(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("--clear")
        assert not r.ok
        assert "--cache" in r.err, r
        assert project.count("alpha") == 0

    def test_cache_takes_no_task(self, project):
        project.zestfile(self.ZESTFILE)
        r = project.zest("--cache", "alpha")
        assert not r.ok
        assert "no task" in r.err, r
        assert project.count("alpha") == 0


class TestClear:
    """ "`zest --cache --clear` empties the cache." """

    def test_clear_empties_the_cache(self, project):
        project.zestfile("""
            from zest import Out
            from zest_testing import record

            def alpha(*, out: Out):
                record("alpha")
                (out / "a.txt").write_text("a")
        """)
        assert project.zest("alpha").ok
        assert project.zest("alpha").ok
        assert project.count("alpha") == 1
        out = project.out_dir("alpha")
        r = project.zest("--cache", "--clear")
        assert r.ok, r
        assert project.count("alpha") == 1, "--clear runs nothing"
        assert (out / "a.txt").read_text() == "a", "outputs in zest-out are untouched"
        assert project.zest("alpha").ok
        assert project.count("alpha") == 2

    def test_clear_leaves_the_log_and_the_reason_of_the_run(self, project):
        """The cache is empty afterwards, but `--log` and `--why` still answer."""
        project.zestfile("""
            from zest import Out
            from zest_testing import record

            def alpha(*, out: Out):
                record("alpha")
                print("ALPHA-LOG-31")
                (out / "a.txt").write_text("a")
        """)
        assert project.zest("alpha").ok
        assert project.zest("--cache", "--clear").ok
        r = project.zest("--cache")
        assert "alpha" not in r.out, "no entries and no saved time"
        assert re.search(r"\blogs\b", r.out), "the log is kept, so it is still charged"
        log = project.zest("alpha", "--log")
        assert log.ok and "ALPHA-LOG-31" in log.output, log
        why = project.zest("alpha", "--why")
        assert why.ok and "alpha" in why.output, why
        assert project.count("alpha") == 1


class TestEviction:
    """ "Each project's cache is kept under 5 GB, unless the `cache-size` setting says otherwise. When
    it's full, at the end of an invocation, Zest removes the entries least worth keeping. An entry's
    worth is the time it would take to recreate, divided by its size, and halved for every week since
    it was last used. So large, quick or long-unused entries go first. Zest keeps a small record of
    every run even after its entry is removed, so `--why` and `--log` still work." """

    # The `cache-size` setting, through its environment variable `ZEST_CACHE_SIZE`. A plain number
    # means bytes (Zestfiles.md, "Settings").
    LIMIT: ClassVar[dict[str, str]] = {"ZEST_CACHE_SIZE": "150000"}

    ZESTFILE = """
        import time
        from zest import Out
        from zest_testing import record

        def costly(*, out: Out):
            record("costly")
            print("COSTLY-LOG-1")
            time.sleep(0.5)
            (out / "c.bin").write_text("c" * 100_000)

        def cheap(*, out: Out):
            record("cheap")
            print("CHEAP-LOG-2")
            (out / "d.bin").write_text("d" * 100_000)
    """

    def _fill(self, project):
        project.zestfile(self.ZESTFILE)
        assert project.zest("costly", env=self.LIMIT).ok
        assert project.zest("cheap", env=self.LIMIT).ok  # the cache is now over its limit

    def test_the_cache_ends_under_four_fifths_of_its_limit_and_log_and_why_answer_for_the_removed_task(self, project):
        """Done when: after the cache went over its size, `--cache` shows at most 80% of it, and `--log` and `--why`
        still answer for the task whose entry was removed."""
        self._fill(project)
        r = project.zest("--cache", env=self.LIMIT)
        assert r.ok, r
        total = re.search(r"^Total (\d+(?:\.\d+)?) (B|KB|MB) of ", r.out, re.MULTILINE)
        assert total, r
        bytes_ = float(total.group(1)) * {"B": 1, "KB": 1000, "MB": 10**6}[total.group(2)]
        assert bytes_ <= 120_000, r
        cheap = next((l for l in r.out.splitlines() if re.search(r"\bcheap\b", l)), None)
        assert cheap is None or "0 entries" in cheap, "the entry that is cheapest to recreate was removed"
        log = project.zest("cheap", "--log", env=self.LIMIT)
        assert log.ok and "CHEAP-LOG-2" in log.output, log
        why = project.zest("cheap", "--why", env=self.LIMIT)
        assert why.ok and re.search(r"\bcheap\b", why.output), why
        assert project.count("cheap") == 1

    def test_cheapest_to_recreate_entry_is_removed_first(self, project):
        self._fill(project)
        r = project.zest("costly", "cheap", env=self.LIMIT)
        assert r.ok, r
        assert project.count("cheap") == 2
        assert project.count("costly") == 1

    def test_entries_are_kept_while_under_the_limit(self, project):
        """The contrast: without the limit nothing is evicted."""
        project.zestfile(self.ZESTFILE)
        assert project.zest("costly", "cheap").ok
        assert project.zest("costly", "cheap").ok
        assert project.count("cheap") == 1 and project.count("costly") == 1

    def test_log_still_works_after_eviction(self, project):
        self._fill(project)
        assert project.zest("costly", "cheap", env=self.LIMIT).ok  # reruns `cheap`; evicts again
        r = project.zest("cheap", "--log", env=self.LIMIT)
        assert r.ok, r
        assert "CHEAP-LOG-2" in r.output

    def test_log_works_for_an_entry_that_was_removed(self, project):
        self._fill(project)
        r = project.zest("cheap", "--log", env=self.LIMIT)
        assert r.ok, r
        assert "CHEAP-LOG-2" in r.output
        assert project.count("cheap") == 1  # --log doesn't run it

    def test_why_still_works_after_eviction(self, project):
        self._fill(project)
        r = project.zest("cheap", "--why", env=self.LIMIT)
        assert r.ok, r
        assert re.search(r"\bcheap\b", r.output), r
        assert project.count("cheap") == 1

    def test_large_entries_go_before_small_ones_of_the_same_cost(self, project):
        """ "worth is the time it would take to recreate, divided by its size" - so the large one goes."""
        project.zestfile("""
            import time
            from zest import Out
            from zest_testing import record

            def big(*, out: Out):
                record("big")
                time.sleep(0.3)
                (out / "b.bin").write_text("b" * 200_000)

            def small(*, out: Out):
                record("small")
                time.sleep(0.3)
                (out / "s.bin").write_text("s" * 10_000)
        """)
        env = {"ZEST_CACHE_SIZE": "150000"}
        assert project.zest("big", "small", env=env).ok
        r = project.zest("big", "small", env=env)
        assert r.ok, r
        assert project.count("big") == 2
        assert project.count("small") == 1

    def test_a_size_with_a_unit_is_accepted(self, project):
        """ "e.g. `ZEST_CACHE_SIZE=20GB`" - and a cache this far under the limit keeps everything."""
        project.zestfile(self.ZESTFILE)
        env = {"ZEST_CACHE_SIZE": "20GB"}
        assert project.zest("costly", "cheap", env=env).ok
        assert project.zest("costly", "cheap", env=env).ok
        assert project.count("cheap") == 1 and project.count("costly") == 1

    def test_the_limit_can_be_set_in_pyproject_toml(self, project):
        """ "unless the `cache-size` setting says otherwise" - `[tool.zest] cache-size = ...`."""
        project.write("pyproject.toml", "[project]\nname = 'p'\n\n[tool.zest]\ncache-size = \"150000\"\n")
        project.zestfile(self.ZESTFILE)
        assert project.zest("costly").ok
        assert project.zest("cheap").ok
        r = project.zest("costly", "cheap")
        assert r.ok, r
        assert project.count("cheap") == 2
        assert project.count("costly") == 1

    def test_default_limit_keeps_modest_caches(self, project):
        """ "kept under 5 GB" - a few megabytes are far below it."""
        project.zestfile(LOCAL.replace('@cached(local=["waves/**"])', "@cached"))
        assert project.zest("sim").ok
        assert project.zest("sim").ok
        assert project.count("sim") == 1
