"""Where a `@modifies` pattern starts, which files it matches, and the check for two tasks matching a file."""

import os

import pytest

from zest.core import ir
from zest.core.check import Reader, RunPaths, check_access
from zest.core.errors import UsageError
from zest.core.graph import Graph
from zest.core.locations import modifies_start
from zest.frontend import globbing


@pytest.mark.parametrize(
    ("pattern", "start"),
    [
        ("rtl/**/*.sv", "/p/rtl"),
        ("rtl/*.sv", "/p/rtl"),
        ("rtl/a*/x.sv", "/p/rtl"),
        ("VERSION", "/p/VERSION"),
        ("rtl/a.sv", "/p/rtl/a.sv"),
        ("*.txt", "/p"),
        ("**/*.sv", "/p"),
        ("../shared/*.sv", "/shared"),
        ("a/b?/c.sv", "/p/a"),
    ],
)
def test_the_start_is_the_longest_wildcard_free_prefix(pattern, start):
    assert modifies_start("/p", pattern) == start


def test_files_matching_lists_matches_once_and_sorted(tmp_path):
    for name in ("rtl/b.sv", "rtl/a.sv", "rtl/sub/c.sv", "rtl/notes.txt", "docs/d.sv"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    found = globbing.files_matching(["rtl/**/*.sv", "rtl/a.sv"], str(tmp_path))
    assert found == [str(tmp_path / "rtl" / n) for n in ("a.sv", "b.sv")] + [str(tmp_path / "rtl/sub/c.sv")]


def test_files_matching_names_nothing_for_a_missing_file_or_empty_glob(tmp_path):
    assert globbing.files_matching(["VERSION", "rtl/*.sv"], str(tmp_path)) == []


def test_files_matching_skips_a_file_name_that_doesnt_exist_yet_and_keeps_the_rest(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    assert globbing.files_matching(["missing.txt", "a.txt"], str(tmp_path)) == [str(tmp_path / "a.txt")]


def test_files_matching_rejects_a_file_name_that_is_a_directory(tmp_path):
    (tmp_path / "dir").mkdir()
    with pytest.raises(UsageError, match="directory"):
        globbing.files_matching(["dir"], str(tmp_path))


def test_files_matching_counts_a_dangling_link_at_a_file_name_as_missing(tmp_path):
    os.symlink("target.txt", tmp_path / "link.txt")
    assert globbing.files_matching(["link.txt"], str(tmp_path)) == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_files_matching_rejects_a_file_name_that_is_a_pipe_and_names_it(tmp_path):
    os.mkfifo(tmp_path / "fifo")
    with pytest.raises(UsageError, match=r"`@modifies` names `fifo`, which isn't a regular file"):
        globbing.files_matching(["fifo"], str(tmp_path))


def test_directory_error_names_a_directory_and_nothing_else(tmp_path):
    (tmp_path / "dir").mkdir()
    (tmp_path / "a.txt").write_text("x")
    assert "is a directory" in (globbing.directory_error("dir", str(tmp_path)) or "")
    assert globbing.directory_error("a.txt", str(tmp_path)) is None
    assert globbing.directory_error("dir/*.sv", str(tmp_path)) is None
    assert globbing.directory_error("missing", str(tmp_path)) is None


def _run(rid, writes, name):
    return RunPaths(rid, f"{name} (block={rid})", name, rid, tuple(writes), (), Reader.TASK, ())


def test_two_runs_modifying_one_file_are_an_error_that_says_how_to_narrow_the_patterns():
    one = _run("a", [ir.Write("/p/rtl/a.sv", ir.WriteKind.MODIFIES)], "fmt")
    two = _run("b", [ir.Write("/p/rtl/a.sv", ir.WriteKind.MODIFIES)], "lint_fix")
    [error] = check_access(Graph(), [one, two])
    first, second = str(error).split("\n")
    assert "/p/rtl/a.sv" in first and "fmt" in first and "lint_fix" in first
    assert "narrow the patterns" in second


def test_runs_modifying_different_files_of_one_directory_are_fine():
    one = _run("a", [ir.Write("/p/rtl/a.sv", ir.WriteKind.MODIFIES)], "fmt")
    two = _run("b", [ir.Write("/p/rtl/b.sv", ir.WriteKind.MODIFIES)], "lint_fix")
    assert check_access(Graph(), [one, two]) == []


def test_a_task_writing_a_directory_over_a_modified_file_is_an_error():
    one = _run("a", [ir.Write("/p/rtl/a.sv", ir.WriteKind.MODIFIES)], "fmt")
    two = _run("b", [ir.Write("/p/rtl", ir.WriteKind.OUT)], "gen")
    [error] = check_access(Graph(), [one, two])
    assert "/p/rtl" in str(error) and "fmt" in str(error) and "gen" in str(error)


def test_modifies_start_joins_with_the_os_separator():
    assert modifies_start(os.sep + "p", "a/b.sv") == os.path.join(os.sep + "p", "a", "b.sv")
