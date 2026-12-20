"""`@modifies` records and the cache entries behind them: what happens when entries are evicted (wiki
Architecture §6, J29). The guide's `## @modifies` section gives the behaviour for files that are present."""

import shutil

from test_modifies import AFTER_A, INSERT_ZESTFILE, ORIGINAL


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
