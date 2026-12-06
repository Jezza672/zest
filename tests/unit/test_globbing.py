"""The files a static source names: wildcards, exact names, order and the errors at evaluation."""

import os
from pathlib import Path

import pytest

from zest.frontend import globbing
from zest.frontend.globbing import EvaluationError, expand, shape_error


def make(root, names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def names(found, root):
    return [str(p.relative_to(root)) for p in found]


def test_a_name_is_a_file_and_the_result_is_absolute_and_normalised(tmp_path):
    make(tmp_path, ["a.toml", "sub/b.toml"])
    found = expand(["a.toml", "sub/../sub/b.toml"], str(tmp_path))
    assert found == [tmp_path / "a.toml", tmp_path / "sub" / "b.toml"]
    assert all(isinstance(p, Path) and p.is_absolute() for p in found)


def test_arguments_come_in_turn_each_sorted_by_code_point_and_each_file_once(tmp_path):
    make(tmp_path, ["b.txt", "C.txt", "a.txt", "z.cfg"])
    found = expand(["z.cfg", "*.txt", "a.txt"], str(tmp_path))
    # `C` sorts before `a` by code point; `a.txt` was already listed by the glob.
    assert names(found, tmp_path) == ["z.cfg", "C.txt", "a.txt", "b.txt"]


def test_a_star_stays_in_one_directory_and_a_double_star_goes_through_directories(tmp_path):
    make(tmp_path, ["rtl/a.sv", "rtl/sub/b.sv", "rtl/sub/deeper/c.sv", "rtl/notes.txt"])
    assert names(expand(["rtl/*.sv"], str(tmp_path)), tmp_path) == ["rtl/a.sv"]
    assert names(expand(["rtl/**/*.sv"], str(tmp_path)), tmp_path) == [
        "rtl/a.sv",
        "rtl/sub/b.sv",
        "rtl/sub/deeper/c.sv",
    ]
    assert names(expand(["rtl/**"], str(tmp_path)), tmp_path) == [
        "rtl/a.sv",
        "rtl/notes.txt",
        "rtl/sub/b.sv",
        "rtl/sub/deeper/c.sv",
    ]


def test_a_question_mark_is_one_character(tmp_path):
    make(tmp_path, ["a1.txt", "a22.txt", "b1.txt"])
    assert names(expand(["a?.txt"], str(tmp_path)), tmp_path) == ["a1.txt"]


def test_square_brackets_are_ordinary_characters(tmp_path):
    make(tmp_path, ["a[1].txt", "a1.txt"])
    assert names(expand(["a[1].txt"], str(tmp_path)), tmp_path) == ["a[1].txt"]
    assert names(expand(["a[?].txt"], str(tmp_path)), tmp_path) == ["a[1].txt"]


def test_wildcards_skip_names_with_a_leading_dot_unless_the_pattern_starts_with_one(tmp_path):
    make(tmp_path, [".hidden.txt", "shown.txt", ".cfg/inner.txt"])
    assert names(expand(["*.txt"], str(tmp_path)), tmp_path) == ["shown.txt"]
    assert names(expand([".*.txt"], str(tmp_path)), tmp_path) == [".hidden.txt"]
    assert names(expand([".cfg/*.txt"], str(tmp_path)), tmp_path) == [".cfg/inner.txt"]
    assert names(expand([".hidden.txt"], str(tmp_path)), tmp_path) == [".hidden.txt"]


def test_a_double_star_doesnt_enter_dot_directories_or_the_output_directory(tmp_path):
    make(tmp_path, ["src/a.v", ".git/x.v", ".zest/y.v", "zest-out/z.v", "src/zest-out/w.v", "src/.cache/v.v"])
    assert names(expand(["**/*.v"], str(tmp_path)), tmp_path) == ["src/a.v"]


def test_a_path_written_into_one_of_those_directories_is_allowed(tmp_path):
    make(tmp_path, [".git/x.v", "zest-out/synth/z.v"])
    assert names(expand([".git/x.v", "zest-out/**/*.v"], str(tmp_path)), tmp_path) == [".git/x.v", "zest-out/synth/z.v"]


def test_names_are_compared_exactly_in_every_part_of_a_pattern(tmp_path):
    make(tmp_path, ["Rtl/Top.sv"])
    assert names(expand(["Rtl/*.sv"], str(tmp_path)), tmp_path) == ["Rtl/Top.sv"]
    with pytest.raises(EvaluationError, match="matches no file"):
        expand(["rtl/*.sv"], str(tmp_path))
    with pytest.raises(EvaluationError, match="Did you mean `Top.sv`"):
        expand(["Rtl/top.sv"], str(tmp_path))


def test_a_missing_name_fails_and_suggests_a_close_one(tmp_path):
    make(tmp_path, ["config.toml"])
    with pytest.raises(EvaluationError) as info:
        expand(["confg.toml"], str(tmp_path))
    assert "`confg.toml` doesn't exist" in str(info.value) and "Did you mean `config.toml`?" in str(info.value)


def test_a_missing_name_fails_even_when_empty_globs_are_allowed(tmp_path):
    with pytest.raises(EvaluationError, match="doesn't exist"):
        expand(["missing.toml"], str(tmp_path), allow_empty=True)


def test_a_directory_named_as_a_file_fails(tmp_path):
    make(tmp_path, ["dir/a.txt"])
    with pytest.raises(EvaluationError, match="is a directory"):
        expand(["dir"], str(tmp_path))


def test_a_dangling_link_fails(tmp_path):
    os.symlink(tmp_path / "nowhere", tmp_path / "broken")
    with pytest.raises(EvaluationError, match="link to something that doesn't exist"):
        expand(["broken"], str(tmp_path))


def test_a_glob_that_matches_nothing_fails_for_that_pattern_unless_allowed(tmp_path):
    make(tmp_path, ["a.sv"])
    with pytest.raises(EvaluationError, match=r"`gen/\*\.sv` matches no file.*allow_empty=True"):
        expand(["*.sv", "gen/*.sv"], str(tmp_path))
    assert names(expand(["*.sv", "gen/*.sv"], str(tmp_path), allow_empty=True), tmp_path) == ["a.sv"]


def test_a_path_argument_is_a_name_and_the_error_hints_at_wildcards(tmp_path):
    make(tmp_path, ["a.sv"])
    with pytest.raises(EvaluationError, match="Path arguments are literal; pass a str to use wildcards"):
        expand([Path("*.sv")], str(tmp_path))
    make(tmp_path, ["star*.txt"])
    assert names(expand([Path("star*.txt")], str(tmp_path)), tmp_path) == ["star*.txt"]


def test_a_link_to_a_file_is_listed_under_its_own_path(tmp_path):
    make(tmp_path, ["real.txt"])
    os.symlink(tmp_path / "real.txt", tmp_path / "alias.txt")
    assert names(expand(["*.txt"], str(tmp_path)), tmp_path) == ["alias.txt", "real.txt"]


def test_a_double_star_follows_links_to_directories_without_going_round_a_loop(tmp_path):
    make(tmp_path, ["real/a.v"])
    os.symlink(tmp_path / "real", tmp_path / "linked")
    os.symlink(tmp_path, tmp_path / "real" / "back")
    found = names(expand(["**/*.v"], str(tmp_path)), tmp_path)
    assert "linked/a.v" in found and "real/a.v" in found
    assert len(found) == len(set(found)) and len(found) < 10


def test_an_absolute_pattern_ignores_the_base(tmp_path):
    make(tmp_path, ["a.txt"])
    assert expand([str(tmp_path / "*.txt")], "/") == [tmp_path / "a.txt"]


@pytest.mark.parametrize(
    ("pattern", "fragment"),
    [("rtl/**.sv", "whole path component"), ("a\\b.sv", "backslash"), ("", "empty"), (5, "isn't a file name")],
)
def test_a_pattern_of_the_wrong_shape_says_why(pattern, fragment):
    assert fragment in (shape_error(pattern) or "")


@pytest.mark.parametrize("pattern", ["a.toml", "rtl/**/*.sv", "**", "a/b?.c", "[x].txt", Path("a/b")])
def test_a_pattern_of_the_right_shape_has_no_error(pattern):
    assert shape_error(pattern) is None


def test_only_a_str_with_a_wildcard_is_a_glob():
    assert globbing.is_glob("a*") and globbing.is_glob("a?")
    assert not globbing.is_glob("a.txt") and not globbing.is_glob(Path("a*"))


def test_an_exact_case_is_needed_in_a_wildcard_part(tmp_path):
    make(tmp_path, ["a.sv"])
    with pytest.raises(EvaluationError, match="matches no file"):
        expand(["*.SV"], str(tmp_path))


def test_a_single_star_lists_files_and_not_directories(tmp_path):
    make(tmp_path, ["rtl/a.sv", "rtl/sub/b.sv"])
    assert names(expand(["rtl/*"], str(tmp_path)), tmp_path) == ["rtl/a.sv"]


def test_the_result_is_sorted_by_path_and_not_in_the_order_the_walk_finds_files(tmp_path):
    make(tmp_path, ["c.v", "b/a.v"])
    assert names(expand(["**/*.v"], str(tmp_path)), tmp_path) == ["b/a.v", "c.v"]


def test_a_pattern_may_step_up_to_the_parent_directory(tmp_path):
    make(tmp_path, ["shared/a.sv", "shared/b.sv", "proj/x.txt"])
    found = expand(["../shared/*.sv"], str(tmp_path / "proj"))
    assert found == [tmp_path / "shared" / "a.sv", tmp_path / "shared" / "b.sv"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs permissions to be enforced")
def test_a_file_below_a_directory_that_cant_be_listed_is_still_found(tmp_path):
    make(tmp_path, ["outer/proj/a.toml"])
    outer = tmp_path / "outer"
    outer.chmod(0o311)
    try:
        assert expand(["a.toml"], str(outer / "proj")) == [outer / "proj" / "a.toml"]
    finally:
        outer.chmod(0o755)
