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


# output locations and exclude ---------------------------------------------------------------------------


def test_output_locations_turn_each_template_field_into_a_wildcard():
    found = globbing.output_locations("/p", ["build/{top}/", "out/seed_{seed}/{hash}/", "reports/"])
    assert found == ("/p/zest-out", "/p/build/*", "/p/out/seed_*/*", "/p/reports")


def test_output_locations_take_an_output_dir_and_further_locations():
    found = globbing.output_locations("/p/sub", ["../up/{x}"], output_dir="o", more=["/p/other/*"])
    assert found == ("/p/sub/o", "/p/up/*", "/p/other/*")


def test_a_double_star_doesnt_go_into_a_directory_that_matches_a_skipped_location(tmp_path):
    make(tmp_path, ["rtl/a.sv", "build/x/g.sv", "build/y/z/h.sv", "build/top.sv", "out/seed_1/ab/s.sv", "r/q.sv"])
    skip = globbing.output_locations(str(tmp_path), ["build/{top}/", "out/seed_{seed}/{hash}/", "r/"])
    found = expand(["**/*.sv"], str(tmp_path), skip=skip)
    assert names(found, tmp_path) == ["build/top.sv", "rtl/a.sv"]


def test_a_template_without_a_field_names_one_directory(tmp_path):
    make(tmp_path, ["reports/a.sv", "reports2/b.sv", "x/reports/c.sv"])
    skip = globbing.output_locations(str(tmp_path), ["reports/"])
    assert names(expand(["**/*.sv"], str(tmp_path), skip=skip), tmp_path) == ["reports2/b.sv", "x/reports/c.sv"]


def test_a_component_that_names_a_skipped_directory_still_reaches_it(tmp_path):
    make(tmp_path, ["build/x/g.sv", "build/x/deep/d.sv", "reports/r.sv"])
    skip = globbing.output_locations(str(tmp_path), ["build/{top}/", "reports/"])
    assert names(expand(["build/*/*.sv"], str(tmp_path), skip=skip), tmp_path) == ["build/x/g.sv"]
    assert names(expand(["reports/r.sv"], str(tmp_path), skip=skip), tmp_path) == ["reports/r.sv"]
    assert names(expand(["build/x/**/*.sv"], str(tmp_path), skip=skip), tmp_path) == [
        "build/x/deep/d.sv",
        "build/x/g.sv",
    ]


def test_exclude_leaves_out_the_files_its_names_and_globs_match(tmp_path):
    make(tmp_path, ["rtl/a.sv", "rtl/old_b.sv", "rtl/sub/old_c.sv", "rtl/c.sv"])
    found = expand(["rtl/**/*.sv"], str(tmp_path), exclude=["rtl/old_*.sv", Path("rtl/c.sv")])
    assert names(found, tmp_path) == ["rtl/a.sv", "rtl/sub/old_c.sv"]
    assert names(expand(["rtl/**/*.sv"], str(tmp_path), exclude=["**/old_*.sv"]), tmp_path) == ["rtl/a.sv", "rtl/c.sv"]


def test_exclude_applies_to_a_listed_name_too(tmp_path):
    make(tmp_path, ["a.toml", "b.toml"])
    assert names(expand(["a.toml", "b.toml"], str(tmp_path), exclude=["a.toml"]), tmp_path) == ["b.toml"]


def test_a_path_exclude_is_a_literal_name_and_not_a_glob(tmp_path):
    make(tmp_path, ["a.sv", "b.sv"])
    assert names(expand(["*.sv"], str(tmp_path), exclude=[Path("*.sv")]), tmp_path) == ["a.sv", "b.sv"]


def test_an_exclude_that_matches_nothing_is_fine(tmp_path):
    make(tmp_path, ["a.sv"])
    assert names(expand(["*.sv"], str(tmp_path), exclude=["nope/**", "zzz*.sv", "gone.sv"]), tmp_path) == ["a.sv"]


def test_an_exclude_ending_in_double_star_leaves_out_everything_below_whatever_the_names(tmp_path):
    make(tmp_path, ["vendor/a.sv", "vendor/.h/b.sv", "vendor/x/y/c.sv", "vendors/d.sv", "top.sv"])
    found = expand(["**/*.sv", "vendor/.h/b.sv", "vendor/a.sv"], str(tmp_path), exclude=["vendor/**"])
    assert names(found, tmp_path) == ["top.sv", "vendors/d.sv"]


def test_an_exclude_directory_can_have_wildcards_in_its_prefix(tmp_path):
    make(tmp_path, ["a/gen/x.sv", "b/gen/y.sv", "b/src/z.sv"])
    assert names(expand(["**/*.sv"], str(tmp_path), exclude=["*/gen/**"]), tmp_path) == ["b/src/z.sv"]


def test_a_double_star_doesnt_walk_into_an_excluded_directory(tmp_path, monkeypatch):
    make(tmp_path, ["vendor/a.sv", "top.sv"])
    entered = []
    real = globbing._entries
    monkeypatch.setattr(globbing, "_entries", lambda d: (entered.append(os.path.basename(d)), real(d))[1])
    expand(["**/*.sv"], str(tmp_path), exclude=["vendor/**"])
    assert "vendor" not in entered


def test_covers_skips_template_directories_for_double_star_only():
    skip = ("/p/build/*",)
    assert not globbing.covers(["**/*.sv"], "/p", "/p/build/x", directory=True, skip=skip)
    assert globbing.covers(["build/*/*.sv"], "/p", "/p/build/x", directory=True, skip=skip)
    assert not globbing.covers(["**/*.sv"], "/p", "/p/build/x/g.sv", skip=skip)
    assert globbing.covers(["**/*.sv"], "/p", "/p/rtl/g.sv", skip=skip)


def test_adjacent_template_fields_make_one_wildcard_and_not_a_double_star():
    assert globbing.output_locations("/p", ["{a}{b}/", "x{a}-{b}/"]) == ("/p/zest-out", "/p/*", "/p/x*-*")


def test_a_wildcard_character_of_a_template_matches_only_itself(tmp_path):
    make(tmp_path, ["a*b/x.sv", "axb/y.sv", "q?/z.sv", "qq/w.sv"])
    skip = globbing.output_locations(str(tmp_path), ["a*b/", "q?/"])
    assert names(expand(["**/*.sv"], str(tmp_path), skip=skip), tmp_path) == ["axb/y.sv", "qq/w.sv"]


def test_adjacent_fields_skip_the_directories_of_one_level_and_not_the_files_beside_them(tmp_path):
    make(tmp_path, ["top.sv", "rtl/a.sv", "build/x/g.sv"])
    skip = globbing.output_locations(str(tmp_path), ["{a}{b}/"])
    assert names(expand(["**/*.sv"], str(tmp_path), skip=skip), tmp_path) == ["top.sv"]
    skip = globbing.output_locations(str(tmp_path), ["build/{a}{b}/"])
    assert names(expand(["**/*.sv"], str(tmp_path), skip=skip), tmp_path) == ["rtl/a.sv", "top.sv"]


@pytest.mark.parametrize(
    ("patterns", "exclude", "files"),
    [
        (["rtl/**/*.sv"], ["rtl/old/**"], ["rtl/old/a.sv", "rtl/old/sub/b.sv"]),
        (["rtl/old/**/*.sv"], ["rtl/old/**"], ["rtl/old/a.sv", "rtl/old/sub/b.sv"]),
        (["rtl/old/*.sv"], ["rtl/old/*.sv"], ["rtl/old/a.sv"]),
        (["rtl/*.sv", "rtl/old/*.sv"], ["rtl/old/*.sv", "rtl/a.sv"], ["rtl/old/a.sv", "rtl/a.sv"]),
    ],
)
def test_a_glob_whose_files_are_all_excluded_matches_no_file(tmp_path, patterns, exclude, files):
    make(tmp_path, files)
    with pytest.raises(EvaluationError, match="matches no file .`exclude` leaves out everything it matches"):
        expand(patterns, str(tmp_path), exclude=exclude)
    assert expand(patterns, str(tmp_path), allow_empty=True, exclude=exclude) == []


def test_a_glob_that_matches_nothing_doesnt_blame_an_unrelated_exclude(tmp_path):
    make(tmp_path, ["rtl/a.sv", "vendor/b.sv"])
    with pytest.raises(EvaluationError, match="matches no file") as caught:
        expand(["rlt/*.sv"], str(tmp_path), exclude=["vendor/**"])
    assert "exclude" not in str(caught.value).split("If that's expected")[0]


def test_an_exclude_that_leaves_other_files_in_a_glob_isnt_an_error(tmp_path):
    make(tmp_path, ["rtl/a.sv", "rtl/old/b.sv"])
    assert names(expand(["rtl/**/*.sv"], str(tmp_path), exclude=["rtl/old/**"]), tmp_path) == ["rtl/a.sv"]


def test_an_exclude_doesnt_reach_a_dot_directory_through_a_wildcard(tmp_path):
    make(tmp_path, [".a/gen/x.sv", "b/gen/y.sv"])
    assert names(
        expand([".a/gen/*.sv", "b/gen/*.sv"], str(tmp_path), allow_empty=True, exclude=["*/gen/**"]), tmp_path
    ) == [".a/gen/x.sv"]


def test_exclude_names_are_compared_exactly(tmp_path):
    make(tmp_path, ["rtl/a.sv"])
    assert names(expand(["rtl/*.sv"], str(tmp_path), exclude=["RTL/a.sv"]), tmp_path) == ["rtl/a.sv"]


def test_an_exclude_can_start_with_up_directory_from_a_subdirectory(tmp_path):
    make(tmp_path, ["sub/a.sv", "sub/b.sv", "other/c.sv"])
    base = str(tmp_path / "sub")
    found = expand(["*.sv", "../other/*.sv"], base, allow_empty=True, exclude=["../other/**", "b.sv"])
    assert names(found, tmp_path) == ["sub/a.sv"]


def test_an_exclude_directory_with_a_trailing_slash_leaves_out_everything_below(tmp_path):
    make(tmp_path, ["vendor/a.sv", "top.sv"])
    assert names(expand(["**/*.sv"], str(tmp_path), exclude=["vendor/**/"]), tmp_path) == ["top.sv"]


def test_a_double_star_doesnt_reach_the_directory_of_a_template_in_its_own_pattern(tmp_path):
    make(tmp_path, ["build/x/g.sv", "build/top.sv"])
    skip = globbing.output_locations(str(tmp_path), ["build/{top}/"])
    assert names(expand(["build/**/*.sv"], str(tmp_path), skip=skip), tmp_path) == ["build/top.sv"]


def test_a_double_star_pattern_below_a_template_directory_still_lists_files_there(tmp_path):
    make(tmp_path, ["build/x/g.sv", "build/x/sub/h.sv"])
    skip = globbing.output_locations(str(tmp_path), ["build/{top}/"])
    assert names(expand(["build/x/**/*.sv"], str(tmp_path), skip=skip), tmp_path) == [
        "build/x/g.sv",
        "build/x/sub/h.sv",
    ]


TREE = [
    "rtl/a.sv",
    "rtl/sub/b.sv",
    "rtl/old/c.sv",
    "build/x/g.sv",
    "build/x/deep/h.sv",
    "zest-out/t/z.sv",
    ".hidden/d.sv",
    "vendor/e.sv",
    "vendor/.h/f.sv",
    "vendor/k/l.sv",
    "gen/m.sv",
]


@pytest.mark.parametrize(
    ("patterns", "exclude", "templates"),
    [
        (["**/*.sv"], [], []),
        (["**/*.sv"], [], ["build/{top}/"]),
        (["**/*.sv"], ["vendor/**"], ["build/{top}/"]),
        (["**/*.sv"], ["rtl/old/*.sv", "gen/m.sv"], []),
        (["build/**/*.sv"], [], ["build/{top}/"]),
        (["build/*/*.sv"], ["build/x/**"], ["build/{top}/"]),
        (["build/*/*.sv", "rtl/*.sv", "rtl/**/*.sv"], [], ["build/{top}/"]),
        (["vendor/**/*.sv", ".hidden/*.sv"], ["vendor/k/**"], []),
        (["**/*.sv"], ["*/old/**"], ["gen/"]),
        (["**/*.sv"], [], ["{a}{b}/"]),
    ],
)
def test_expand_and_covers_agree_on_a_real_tree(tmp_path, patterns, exclude, templates):
    make(tmp_path, TREE)
    root = str(tmp_path)
    skip = globbing.output_locations(root, templates)
    listed = {str(p) for p in expand(patterns, root, allow_empty=True, exclude=exclude, skip=skip)}
    every = {str(tmp_path / n) for n in TREE}
    covered = {f for f in every if globbing.covers(patterns, root, f, exclude=exclude, skip=skip)}
    assert listed == covered
