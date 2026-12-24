"""`@modifies` records and the cache entries behind them: what happens when entries are evicted (wiki
Architecture §6, J29). The guide's `## @modifies` section gives the behaviour for files that are present."""

import os
import shutil

from support.modifies_cases import AFTER_A, INSERT_ZESTFILE, ORIGINAL

from zest.state import modifies


def _setup(project):
    project.zestfile(INSERT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    project.write("rtl/b.sv", "module b;\n")


def _evict(project):
    shutil.rmtree(project.path(".zest/cache"))


def test_skip_survives_eviction(project):
    _setup(project)
    assert project.zest("insert_block").ok
    _evict(project)
    r = project.zest("insert_block")
    assert r.ok, r
    assert project.count("insert_block") == 1
    assert project.read("rtl/a.sv") == AFTER_A


def test_a_before_state_whose_after_files_were_evicted_runs(project):
    _setup(project)
    assert project.zest("insert_block").ok
    _evict(project)
    project.write("rtl/a.sv", ORIGINAL)
    project.write("rtl/b.sv", "module b;\n")
    r = project.zest("insert_block")
    assert r.ok, r
    assert project.count("insert_block") == 2
    assert project.read("rtl/a.sv") == AFTER_A


def test_a_mix_whose_after_files_were_evicted_stops_without_changing_anything(project):
    _setup(project)
    assert project.zest("insert_block").ok
    _evict(project)
    project.write("rtl/a.sv", ORIGINAL)  # reverted; b.sv still has the change
    r = project.zest("insert_block")
    assert not r.ok, r
    assert "rtl/a.sv" in r.err and "--rerun" in r.err
    assert project.count("insert_block") == 1
    assert project.read("rtl/a.sv") == ORIGINAL
    assert project.read("rtl/b.sv") == "module b;\n// block A\n"


def test_rerun_runs_a_mix_whose_after_files_were_evicted(project):
    _setup(project)
    assert project.zest("insert_block").ok
    _evict(project)
    project.write("rtl/a.sv", ORIGINAL)
    r = project.zest("insert_block", "--rerun")
    assert r.ok, r
    assert project.count("insert_block") == 2


def test_two_records_for_one_forced_rerun_skip_the_later_state(project):
    _setup(project)
    assert project.zest("insert_block").ok
    assert project.zest("insert_block", "--rerun").ok
    assert project.count("insert_block") == 2
    twice = project.read("rtl/a.sv")
    r = project.zest("insert_block")
    assert r.ok, r
    assert project.count("insert_block") == 2
    assert project.read("rtl/a.sv") == twice


OUT_ZESTFILE = """
    from pathlib import Path
    from zest import Out, modifies
    from zest_testing import record

    @modifies("rtl/*.sv")
    def fmt(out: Out):
        record("fmt")
        (out / "report.txt").write_text("report\\n")
        for f in sorted(Path(__file__).parent.glob("rtl/*.sv")):
            f.write_text(f.read_text() + "// block A\\n")
"""


def test_restoring_a_task_with_out_and_modifies_restores_its_output_directory(project):
    project.zestfile(OUT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    out = project.out_dir("fmt")
    shutil.rmtree(out)
    project.write("rtl/a.sv", ORIGINAL)
    r = project.zest("fmt")
    assert r.ok, r
    assert project.count("fmt") == 1
    assert project.read("rtl/a.sv") == AFTER_A
    assert (out / "report.txt").read_text() == "report\n"


def test_skipping_a_task_with_out_and_modifies_whose_entry_was_evicted_checks_the_output_directory(project):
    project.zestfile(OUT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    _evict(project)
    r = project.zest("fmt")
    assert r.ok, r
    assert project.count("fmt") == 1
    assert (project.out_dir("fmt") / "report.txt").read_text() == "report\n"


def test_skipping_a_task_with_out_and_modifies_whose_entry_was_evicted_stops_when_the_output_directory_changed(project):
    project.zestfile(OUT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    _evict(project)
    (project.out_dir("fmt") / "report.txt").write_text("edited\n")
    r = project.zest("fmt")
    assert not r.ok, r
    assert "--rerun" in r.err
    assert project.count("fmt") == 1


def test_skipping_a_task_with_out_and_modifies_restores_a_missing_output_directory(project):
    project.zestfile(OUT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    out = project.out_dir("fmt")
    shutil.rmtree(out)
    r = project.zest("fmt")
    assert r.ok, r
    assert project.count("fmt") == 1
    assert project.read("rtl/a.sv") == AFTER_A
    assert (out / "report.txt").read_text() == "report\n"


def test_a_pattern_that_names_a_directory_is_an_error_that_names_the_fix(project):
    project.zestfile("""
        from zest import modifies

        @modifies("rtl")
        def fmt():
            pass
    """)
    project.write("rtl/a.sv", ORIGINAL)
    r = project.zest("fmt")
    assert not r.ok, r
    assert "rtl" in r.err and "directory" in r.err and "glob" in r.err


COUNTER_ZESTFILE = """
    from pathlib import Path
    from zest import modifies, needs
    from zest_testing import record

    @modifies("rtl/*.sv")
    def fmt():
        record("fmt")
        counter = Path(__file__).parent / "counter.txt"
        runs = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(runs))
        return runs

    def show(value=needs(fmt)):
        record("show", value=value)
"""


def test_a_skipped_run_that_changed_nothing_returns_the_value_it_stored(project):
    project.zestfile(COUNTER_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    assert project.zest("fmt").ok
    assert project.count("fmt") == 1
    assert project.zest("show").ok
    assert [e["value"] for e in project.events("show")] == [1]


FILES_AND_RESULT_ZESTFILE = """
    from pathlib import Path
    from zest import modifies, needs
    from zest_testing import record

    @modifies("rtl/*.sv")
    def fmt():
        record("fmt")
        for f in sorted(Path(__file__).parent.glob("rtl/*.sv")):
            f.write_text(f.read_text() + "// block A\\n")
        return 42

    def use(x=needs(fmt)):
        record("use")
"""


def test_a_dependant_runs_again_when_the_task_left_the_files_in_another_state(project):
    project.zestfile(FILES_AND_RESULT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("use").ok
    project.write("rtl/a.sv", "module unseen;\n")
    r = project.zest("use")
    assert r.ok, r
    assert project.count("fmt") == 2
    assert project.count("use") == 2


def test_the_after_state_wins_over_another_records_before_state(project):
    project.zestfile(INSERT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("insert_block").ok
    assert project.zest("insert_block", "--rerun").ok
    assert project.count("insert_block") == 2
    project.write("rtl/a.sv", AFTER_A)  # the after state of the first run, the before state of the second
    r = project.zest("insert_block")
    assert r.ok, r
    assert project.count("insert_block") == 2
    assert project.read("rtl/a.sv") == AFTER_A


def test_a_forced_rerun_over_unseen_content_doesnt_warn(project):
    project.zestfile(INSERT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    first = project.zest("insert_block", "--rerun")
    assert first.ok, first
    project.write("rtl/a.sv", "module unseen;\n")
    again = project.zest("insert_block", "--rerun")
    assert again.ok, again
    for r in (first, again):
        assert "warning:" not in r.err, r


def _before_state_entry(project):
    """The cache entry that holds the files of the state a run found, which is the only `before` it has."""
    (task_dir,) = project.path(".zest/modifies").iterdir()
    (key_dir,) = task_dir.iterdir()
    before = next((key_dir / "records").iterdir()).name
    return project.path(".zest/cache") / task_dir.name / modifies.state_key(key_dir.name, before)


def test_files_that_cant_be_put_back_without_a_copy_of_the_replaced_content_stop_the_restore(project):
    _setup(project)
    assert project.zest("insert_block").ok
    _before_state_entry(project).unlink()
    project.write("rtl/a.sv", ORIGINAL)
    project.write("rtl/b.sv", "module b;\n")
    r = project.zest("insert_block")
    assert not r.ok, r
    assert "rtl/a.sv" in r.err and "--force" in r.err
    assert project.read("rtl/a.sv") == ORIGINAL
    assert project.count("insert_block") == 1
    r = project.zest("insert_block", "--force")
    assert r.ok, r
    assert project.read("rtl/a.sv") == AFTER_A
    assert project.count("insert_block") == 1


def test_skipping_a_task_whose_output_directory_cant_be_restored_stops(project):
    project.zestfile(OUT_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    out = project.out_dir("fmt")
    shutil.rmtree(out)
    _evict(project)
    r = project.zest("fmt")
    assert not r.ok, r
    assert "--rerun" in r.err and "fmt" in r.err
    assert project.count("fmt") == 1
    assert project.read("rtl/a.sv") == AFTER_A


LOCAL_ZESTFILE = """
    from pathlib import Path
    from zest import Out, cached, modifies
    from zest_testing import record

    @modifies("rtl/*.sv")
    @cached(local=["big.bin"])
    def fmt(out: Out):
        record("fmt")
        (out / "big.bin").write_text("big\\n")
        for f in sorted(Path(__file__).parent.glob("rtl/*.sv")):
            f.write_text(f.read_text() + "// block A\\n")
"""


def test_skipping_a_task_whose_local_output_is_gone_stops(project):
    project.zestfile(LOCAL_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    (project.out_dir("fmt") / "big.bin").unlink()
    r = project.zest("fmt")
    assert not r.ok, r
    assert "--rerun" in r.err
    assert project.count("fmt") == 1
    assert project.read("rtl/a.sv") == AFTER_A


def test_a_file_name_that_is_a_pipe_is_an_error_without_a_traceback(project):
    project.zestfile("""
        from zest import modifies

        @modifies("fifo")
        def fmt():
            pass
    """)
    os.mkfifo(project.path("fifo"))
    r = project.zest("fmt")
    assert not r.ok, r
    assert "`fifo`" in r.err and "regular file" in r.err
    assert "Traceback" not in r.err


def test_a_dangling_link_at_a_file_name_counts_as_a_missing_file(project):
    project.zestfile("""
        from pathlib import Path
        from zest import modifies
        from zest_testing import record

        @modifies("link.txt")
        def fmt():
            record("fmt")
            (Path(__file__).parent / "link.txt").write_text("through the link\\n")
    """)
    os.symlink("target.txt", project.path("link.txt"))
    r = project.zest("fmt")
    assert r.ok, r
    assert project.count("fmt") == 1
    assert project.read("target.txt") == "through the link\n"


CREATES_ZESTFILE = """
    from pathlib import Path
    from zest import creates, modifies
    from zest_testing import record

    @modifies("rtl/*.sv")
    @creates("report.txt")
    def fmt():
        record("fmt")
        Path("report.txt").write_text("report\\n")
        for f in sorted(Path(__file__).parent.glob("rtl/*.sv")):
            f.write_text(f.read_text() + "// block A\\n")
"""


def test_skipping_a_task_with_creates_and_modifies_whose_entry_was_evicted_carries_on_when_the_file_is_intact(project):
    project.zestfile(CREATES_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    _evict(project)
    r = project.zest("fmt")
    assert r.ok, r
    assert project.count("fmt") == 1


def test_skipping_a_task_with_creates_and_modifies_whose_entry_was_evicted_stops_when_the_file_was_edited(project):
    project.zestfile(CREATES_ZESTFILE)
    project.write("rtl/a.sv", ORIGINAL)
    assert project.zest("fmt").ok
    _evict(project)
    project.write("report.txt", "edited\n")
    r = project.zest("fmt")
    assert r.code == 1, r
    assert "--rerun" in r.err
    assert project.read("report.txt") == "edited\n"
    assert project.count("fmt") == 1
