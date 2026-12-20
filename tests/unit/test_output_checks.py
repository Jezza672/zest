"""The path trie, the checks of writes and reads, template rendering and path extraction (wiki Architecture §4)."""

from pathlib import Path

import pytest

from zest.core import ir
from zest.core.check import (
    ERRORS_SHOWN,
    AccessSet,
    Reader,
    RunPaths,
    check_access,
    format_errors,
    static_source_conflict,
)
from zest.core.encoding import encode, encode_param, paths_in
from zest.core.errors import CheckError, UsageError
from zest.core.graph import Deferred, Edge, Graph
from zest.core.locations import render_template
from zest.core.pathtrie import PathTrie


def test_trie_same_path():
    trie = PathTrie[str]()
    assert trie.add("/a/b", "x") == []
    assert trie.add("/a//b/", "y") == [("/a/b", "x")]


def test_trie_nesting_both_ways():
    trie = PathTrie[str]()
    trie.add("/a/b/c", "inner")
    assert trie.overlaps("/a/b") == [("/a/b/c", "inner")]
    trie.add("/a", "outer")
    assert [o for _, o in trie.overlaps("/a/b/c")] == ["outer", "inner"]


def test_trie_siblings_and_prefix_names_do_not_overlap():
    trie = PathTrie[str]()
    trie.add("/a/bc", "x")
    assert trie.overlaps("/a/b") == []
    assert trie.overlaps("/a/bcd") == []


def _graph(*edges: tuple[str, str]) -> Graph:
    graph = Graph()
    for consumer, producer in edges:
        graph.edges.setdefault(consumer, []).append(Edge(consumer, None, (producer,), (), (), None))
    return graph


def _run(rid, writes=(), reads=(), kind=Reader.TASK, task="t", values=(), name=None):
    """A run labelled `name (block=<rid>)`, as a run of a task with a value is."""
    return RunPaths(rid, f"{name or rid} (block={rid})", name or rid, task, tuple(writes), tuple(reads), kind, values)


def test_two_runs_writing_one_path_name_it():
    errors = check_access(
        Graph(), [_run("a", [ir.Write("/p/out", ir.WriteKind.OUT)]), _run("b", [ir.Write("/p/out", ir.WriteKind.OUT)])]
    )
    assert len(errors) == 1
    assert "/p/out" in str(errors[0])


def test_nested_writes_conflict():
    errors = check_access(
        Graph(),
        [_run("a", [ir.Write("/p/out", ir.WriteKind.OUT)]), _run("b", [ir.Write("/p/out/x.h", ir.WriteKind.CREATES)])],
    )
    assert len(errors) == 1
    assert "/p/out/x.h" in str(errors[0])
    assert "which is inside `/p/out`, a path that `a (block=a)` writes" in str(errors[0])


def test_one_run_may_write_inside_its_own_directory():
    assert (
        check_access(
            Graph(), [_run("a", [ir.Write("/p/out", ir.WriteKind.OUT), ir.Write("/p/out/x", ir.WriteKind.CREATES)])]
        )
        == []
    )


def test_hash_clash_wording():
    one = _run("a", [ir.Write("/p/h", ir.WriteKind.OUT, True)], values=(("n", b"1"),))
    two = _run("b", [ir.Write("/p/h", ir.WriteKind.OUT, True)], values=(("n", b"2"),))
    (error,) = check_access(Graph(), [one, two])
    assert "hash clash" in str(error)


def test_runs_that_differ_only_in_unkeyed_values_say_so():
    one = _run("a", [ir.Write("/p/h", ir.WriteKind.OUT, True)], values=(("n", b"1"),))
    two = _run("b", [ir.Write("/p/h", ir.WriteKind.OUT, True)], values=(("n", b"1"),))
    (error,) = check_access(Graph(), [one, two])
    assert "Unkeyed" in str(error)
    assert "hash clash" not in str(error)


def test_template_runs_sharing_a_directory_are_not_a_hash_clash():
    one = _run("a", [ir.Write("/p/s", ir.WriteKind.OUT)], values=(("n", b"1"),))
    two = _run("b", [ir.Write("/p/s", ir.WriteKind.OUT)], values=(("n", b"2"),))
    (error,) = check_access(Graph(), [one, two])
    assert "hash clash" not in str(error)
    assert "/p/s" in str(error)


def test_read_of_a_write_without_a_path_is_an_error():
    writer = _run("w", [ir.Write("/p/gen/regs.h", ir.WriteKind.CREATES)], name="writer")
    reader = _run("r", reads=["/p/gen/regs.h"], name="reader")
    (error,) = check_access(Graph(), [writer, reader])
    assert "/p/gen/regs.h" in str(error)
    assert "needs(writer)" in str(error)
    assert "needs(writer (" not in str(error)
    assert "to `reader`" in str(error)


def test_read_inside_a_written_directory_is_an_error():
    writer = _run("w", [ir.Write("/p/out", ir.WriteKind.OUT)])
    reader = _run("r", reads=["/p/out/file.txt"])
    assert len(check_access(Graph(), [writer, reader])) == 1


@pytest.mark.parametrize("edges", [[("r", "w")], [("w", "r")], [("r", "m"), ("m", "w")]])
def test_a_path_in_either_direction_orders_them(edges):
    writer = _run("w", [ir.Write("/p/x", ir.WriteKind.CREATES)])
    reader = _run("r", reads=["/p/x"])
    assert check_access(_graph(*edges), [writer, reader]) == []


def test_a_run_reading_its_own_write_is_fine():
    assert check_access(Graph(), [_run("a", [ir.Write("/p/x", ir.WriteKind.CREATES)], reads=["/p/x"])]) == []


def test_unrelated_read_is_fine():
    assert check_access(Graph(), [_run("w", [ir.Write("/p/x", ir.WriteKind.CREATES)]), _run("r", reads=["/p/y"])]) == []


def test_a_source_ordered_after_the_task_is_fine():
    access = AccessSet(_graph(("s", "w")))
    access.add_writes(_run("w", [ir.Write("/p/gen/a.h", ir.WriteKind.CREATES)]))
    assert access.add_reads(_run("s", reads=["/p/gen/a.h"], kind=Reader.SOURCE)) == []


def test_a_write_added_later_is_checked_against_recorded_reads():
    access = AccessSet(Graph())
    access.add_reads(_run("s", reads=["/p/gen/a.h"], kind=Reader.SOURCE))
    (error,) = access.add_writes(_run("w", [ir.Write("/p/gen/a.h", ir.WriteKind.CREATES)]))
    assert "/p/gen/a.h" in str(error)


def _enc(**values):
    return {k: encode(v) for k, v in values.items()}


def test_template_renders_values_and_hash_of_the_rest():
    a = render_template("b/{seed}/{hash}", _enc(seed=3, cfg="a"), ["seed", "cfg"])
    b = render_template("b/{seed}/{hash}", _enc(seed=3, cfg="b"), ["seed", "cfg"])
    assert a.startswith("b/3/") and a != b and len(a.split("/")[-1]) == 12


def test_template_hash_ignores_unkeyed_values():
    a = render_template("{hash}", _enc(cfg="a", jobs=1), ["cfg"])
    b = render_template("{hash}", _enc(cfg="a", jobs=2), ["cfg"])
    assert a == b


def test_template_with_an_unknown_name_is_a_usage_error():
    with pytest.raises(UsageError, match="nope"):
        render_template("x/{nope}", _enc(seed=1), ["seed"])


def test_paths_in_finds_nested_paths():
    value = {"a": [Path("/x"), 3], "b": (Path("/y"),)}
    assert sorted(paths_in(encode(value))) == ["/x", "/y"]
    assert paths_in(encode("/x")) == []
    assert paths_in(encode(Path("/z"))) == ["/z"]


def test_paths_in_finds_paths_in_sets_and_behind_a_parameter():
    assert sorted(paths_in(encode({Path("/s1"), Path("/s2")}))) == ["/s1", "/s2"]
    assert paths_in(encode_param("m", "p", encode(Path("/q")))) == ["/q"]


def test_a_run_ordered_only_through_a_deferred_fan_outs_producer_is_ordered():
    graph = Graph()
    graph.deferred["n"] = Deferred("n", "r", "p", "prove", (("prop", "w"),))
    graph.edges["r"] = [Edge("r", "x", (), (), (), "n")]
    writer = _run("w", [ir.Write("/p/x", ir.WriteKind.CREATES)])
    reader = _run("r", reads=["/p/x"])
    assert check_access(graph, [writer, reader]) == []


def test_without_the_deferred_edge_the_same_runs_conflict():
    writer = _run("w", [ir.Write("/p/x", ir.WriteKind.CREATES)])
    reader = _run("r", reads=["/p/x"])
    assert len(check_access(Graph(), [writer, reader])) == 1


def test_forgetting_a_run_takes_its_writes_and_reads_out_of_the_set():
    access = AccessSet(Graph())
    access.add_writes(_run("a", [ir.Write("/p/x", ir.WriteKind.CREATES)]))
    access.add_reads(_run("a", reads=["/p/y"]))
    access.forget(["a"])
    assert access.add_writes(_run("b", [ir.Write("/p/x", ir.WriteKind.CREATES)])) == []
    assert access.add_reads(_run("c", reads=["/p/x"])) != []
    assert access.add_writes(_run("d", [ir.Write("/p/y", ir.WriteKind.CREATES)])) == []


def test_forgetting_one_run_keeps_the_others():
    access = AccessSet(Graph())
    access.add_writes(_run("a", [ir.Write("/p/x", ir.WriteKind.CREATES)]))
    access.add_writes(_run("b", [ir.Write("/p/z", ir.WriteKind.CREATES)]))
    access.forget(["a"])
    assert len(access.add_writes(_run("c", [ir.Write("/p/z", ir.WriteKind.CREATES)]))) == 1


def test_trie_remove_takes_out_only_the_named_owner():
    trie = PathTrie[str]()
    first, second = "x", "y"
    trie.add("/a", first)
    trie.add("/a", second)
    trie.remove("/a", first)
    assert [o for _, o in trie.overlaps("/a")] == ["y"]
    trie.remove("/missing", "y")
    assert len(trie.overlaps("/a")) == 1


def test_static_source_conflict_uses_the_writers_task_name():
    writer = _run("w", [ir.Write("/p/gen/a.h", ir.WriteKind.CREATES)], name="regs")
    source = _run("s", name="source('gen/*.h')")
    error = static_source_conflict(source, "/p/gen/a.h", writer, writer.writes[0], "gen/*.h", "/p")
    assert "needs(regs)" in str(error)
    assert "needs(regs (" not in str(error)
    assert "@source" in str(error)


# the messages of reads against writes ---------------------------------------------------------------------


def _conflict(reader, writer):
    """The single error of a reader against a writer that no edge orders."""
    errors = check_access(Graph(), [writer, reader])
    assert len(errors) == 1
    return str(errors[0])


def test_a_read_of_a_created_file_says_the_two_could_race_and_suggests_needs():
    writer = _run("w", [ir.Write("/p/gen/regs.h", ir.WriteKind.CREATES)], name="writer")
    reader = _run("r", reads=["/p/gen/regs.h"], name="reader")
    first, second = _conflict(reader, writer).split("\n")
    assert first.startswith("`reader (block=r)` reads `/p/gen/regs.h`, which `writer (block=w)` creates, and neither")
    assert "could read it before or while" in first
    assert second == "add `needs(writer)` to `reader` to put them in order"


def test_a_read_inside_a_written_directory_names_the_directory_and_suggests_needs():
    writer = _run("w", [ir.Write("/p/out/x", ir.WriteKind.OUT)], name="writer")
    reader = _run("r", reads=["/p/out/x/a.v"], name="reader")
    first, second = _conflict(reader, writer).split("\n")
    assert "reads `/p/out/x/a.v`, which is inside `/p/out/x`, which `writer (block=w)` writes" in first
    assert "needs(writer)" in second


def test_a_read_of_a_directory_around_a_write_says_zest_cant_see_inside_and_narrows_before_needs():
    writer = _run("w", [ir.Write("/p/zest-out/synth/3f2a", ir.WriteKind.OUT)], name="synth")
    reader = _run("r", reads=["/p"], name="lint")
    first, second = _conflict(reader, writer).split("\n")
    assert "reads the directory `/p`, which contains `/p/zest-out/synth/3f2a/`, which `synth (block=w)` writes" in first
    assert "Zest can't tell which files a tool reads inside a directory" in first
    assert first.endswith("so `lint` could read those files half-written")
    assert first.count("lint (") == 1 and second.count("lint (") == 0
    assert second.index("narrower directory") < second.index("needs(synth)")
    assert "list of files from a source" in second
    assert "add `needs(synth)` to `lint`" in second


@pytest.mark.parametrize(
    ("kind", "verb"),
    [(ir.WriteKind.OUT, "writes"), (ir.WriteKind.CREATES, "creates"), (ir.WriteKind.MODIFIES, "modifies")],
)
def test_the_verb_of_a_directory_read_conflict_matches_the_kind_of_write(kind, verb):
    writer = _run("w", [ir.Write("/p/g/x", kind)], name="synth")
    reader = _run("r", reads=["/p/g"], name="lint")
    assert f"`synth (block=w)` {verb}" in _conflict(reader, writer)


def test_a_source_result_reads_as_returns_in_both_shapes():
    writer = _run(
        "w", [ir.Write("/p/gen/regs.h", ir.WriteKind.CREATES), ir.Write("/p/o/x", ir.WriteKind.OUT)], name="writer"
    )
    file_level = _conflict(_run("s", reads=["/p/gen/regs.h"], kind=Reader.SOURCE, name="src"), writer)
    assert "`src (block=s)` returns `/p/gen/regs.h`" in file_level
    assert "needs(writer)" in file_level
    around = _conflict(_run("s", reads=["/p/o"], kind=Reader.SOURCE, name="src"), writer)
    assert "returns the directory `/p/o`" in around
    assert "narrower directory" in around


def test_a_static_source_whose_pattern_goes_inside_a_written_directory_doesnt_suggest_needs():
    writer = _run("w", [ir.Write("/p/build/x", ir.WriteKind.OUT)], name="gen")
    source = _run("s", name="rtl")
    error = str(static_source_conflict(source, "/p/build/x", writer, writer.writes[0], "**/*.sv", "/p"))
    first, second = error.split("\n")
    assert first.startswith("`rtl (block=s)` could list files in `/p/build/x/`, which `gen (block=w)` writes")
    assert "its pattern `**/*.sv` goes inside it" in first
    assert "a static source isn't ordered after any task" in first
    assert "needs(" not in error
    assert " lists " not in error
    assert "narrow the pattern so it doesn't reach `build/x/`" in second
    assert 'exclude=["build/x/**"]' in second


def test_the_hint_of_a_static_source_is_relative_to_its_base_even_outside_it():
    writer = _run("w", [ir.Write("/q/build", ir.WriteKind.OUT)], name="gen")
    error = str(
        static_source_conflict(_run("s", name="rtl"), "/q/build", writer, writer.writes[0], "../q/**", "/p/rtl")
    )
    assert 'exclude=["../../q/build/**"]' in error


def test_a_static_source_whose_pattern_matches_a_created_file_says_how_to_list_it_after_the_task():
    writer = _run("w", [ir.Write("/p/src/generated/x.svh", ir.WriteKind.CREATES)], name="regs")
    error = str(
        static_source_conflict(
            _run("s", name="rtl"), "/p/src/generated/x.svh", writer, writer.writes[0], "src/**/*.svh", "/p"
        )
    )
    first, second = error.split("\n")
    assert first.startswith("`rtl (block=s)` could list `/p/src/generated/x.svh`, which `regs (block=w)` creates")
    assert "its pattern `src/**/*.svh` matches it" in first
    assert 'narrow the pattern or add `exclude=["src/generated/x.svh"]` if `rtl (block=s)` shouldn\'t list it' in second
    assert "write a `@source` that takes the task with `needs(regs)` and list the files there" in second
    assert "separate invocations" not in error


def test_a_static_source_over_a_modified_file_doesnt_suggest_excluding_it():
    writer = _run("w", [ir.Write("/p/gen/a.sv", ir.WriteKind.MODIFIES)], name="fmt")
    error = str(static_source_conflict(_run("s", name="rtl"), "/p/gen/a.sv", writer, writer.writes[0], "**/*.sv", "/p"))
    first, second = error.split("\n")
    assert "which `fmt (block=w)` modifies" in first
    assert "exclude" not in error
    assert "narrow the pattern" in second
    assert "write a `@source` that takes the task with `needs(fmt)`" in second


def test_format_errors_lists_each_message_once_and_says_how_many_more():
    one = CheckError("same")
    assert format_errors([one, one, CheckError("same")]) == "same"
    many = [CheckError(f"problem {i}") for i in range(ERRORS_SHOWN + 3)]
    lines = format_errors(many).splitlines()
    assert lines[:ERRORS_SHOWN] == [f"problem {i}" for i in range(ERRORS_SHOWN)]
    assert lines[-1] == "3 more problems like these were found"
    assert len(lines) == ERRORS_SHOWN + 1


def test_format_errors_counts_distinct_messages_before_cutting():
    errors = [CheckError(f"problem {i % 2}") for i in range(20)]
    assert format_errors(errors) == "problem 0\nproblem 1"


def test_check_access_adds_to_the_set_it_is_given():
    access = AccessSet(Graph())
    assert check_access(Graph(), [_run("a", [ir.Write("/p/x", ir.WriteKind.CREATES)])], access) == []
    assert len(access.add_writes(_run("b", [ir.Write("/p/x", ir.WriteKind.CREATES)]))) == 1


@pytest.mark.parametrize(
    ("patterns", "path", "expected"),
    [
        (["gen/*.h"], "/p/gen/regs.h", True),
        (["gen/*.h"], "/p/gen/regs.c", False),
        (["gen/regs.h"], "/p/gen/regs.h", True),
        ([Path("gen/regs.h")], "/p/gen/regs.h", True),
        (["gen/*.h"], "/p/gen", True),
        (["gen/*.h"], "/p/other", False),
        (["**/*.h"], "/p/rtl/deep/x.h", True),
        (["**/*.h"], "/p/zest-out/t/abc", False),
        (["**/*.h"], "/p/.hidden/x.h", False),
        (["*.h"], "/p/.x.h", False),
        (["gen/*.h", "other/*.c"], "/p/other/a.c", True),
        (["/abs/*.h"], "/abs/a.h", True),
        (["../up/*.h"], "/up/a.h", True),
    ],
)
def test_a_static_source_covers_a_path_it_could_list(patterns, path, expected):
    from zest.frontend import globbing

    assert globbing.covers(patterns, "/p", path) is expected


@pytest.mark.parametrize(
    ("patterns", "path", "expected"),
    [
        (["reports/*"], "/p/reports/alu", False),
        (["*"], "/p/reports", False),
        (["reports/*/*.txt"], "/p/reports/alu", True),
        (["**/*.txt"], "/p/reports/alu", True),
        (["other/*"], "/p/reports/alu", False),
    ],
)
def test_a_static_source_covers_a_written_directory_only_by_listing_something_inside_it(patterns, path, expected):
    from zest.frontend import globbing

    assert globbing.covers(patterns, "/p", path, directory=True) is expected


@pytest.mark.parametrize(
    ("patterns", "path", "directory", "skip", "expected"),
    [
        (["**/*.sv"], "/p/build/x", True, ["/p/build/*"], False),
        (["**/*.sv"], "/p/build/x", True, [], True),
        (["**/*.sv"], "/p/out/seed_1/ab", True, ["/p/out/seed_*/*"], False),
        (["**/*.sv"], "/p/out/seed_1", True, ["/p/out/seed_*/*"], True),
        (["**/*.sv"], "/p/gen/regs.sv", False, ["/p/gen"], False),
        (["**/*.sv"], "/p/rtl/regs.sv", False, ["/p/gen"], True),
        (["build/*/*.sv"], "/p/build/x", True, ["/p/build/*"], True),
        (["build/x/a.sv"], "/p/build/x/a.sv", False, ["/p/build/*"], True),
    ],
)
def test_covers_leaves_out_the_directories_of_output_templates_for_a_double_star_only(
    patterns, path, directory, skip, expected
):
    from zest.frontend import globbing

    assert globbing.covers(patterns, "/p", path, directory=directory, skip=skip) is expected


@pytest.mark.parametrize(
    ("path", "directory", "exclude", "expected"),
    [
        ("/p/src/generated/x.svh", False, ["src/generated/x.svh"], False),
        ("/p/src/generated/x.svh", False, ["src/generated/*.svh"], False),
        ("/p/src/generated/x.svh", False, ["src/generated/**"], False),
        ("/p/src/generated/x.svh", False, ["src/other/**"], True),
        ("/p/src/.gen/x.svh", False, ["src/.gen/**"], False),
        ("/p/src/generated/x.svh", False, ["*/generated/**"], False),
        ("/p/src/generated/x.svh", False, ["nothing.sv"], True),
        ("/p/src/generated/x.svh", False, [Path("src/generated/*.svh")], True),
        ("/p/build/x", True, ["build/x/**"], False),
        ("/p/build/x/sub", True, ["build/x/**"], False),
        ("/p/build/x", True, ["build/**"], False),
        ("/p/build", True, ["build/x/**"], True),
        ("/p/build/x", True, ["build/x/*.sv"], True),
    ],
)
def test_covers_honours_exclude(path, directory, exclude, expected):
    from zest.frontend import globbing

    assert globbing.covers(["**/*.svh", "build/**/*.sv"], "/p", path, directory=directory, exclude=exclude) is expected


def test_covering_names_the_first_pattern_that_covers():
    from zest.frontend import globbing

    assert globbing.covering(["a/*.sv", "**/*.svh", "src/**"], "/p", "/p/src/x.svh") == "**/*.svh"
    assert globbing.covering([Path("a.sv")], "/p", "/p/b.sv") is None


@pytest.mark.parametrize(
    ("patterns", "path", "exclude", "expected"),
    [
        (["build/*/*.sv"], "/p/build/x", ["build/x/**"], False),
        (["build/*/*.sv"], "/p/build/y", ["build/x/**"], True),
        (["build/x/a.sv"], "/p/build/x", ["build/x/**"], False),
        (["build/x/a.sv"], "/p/build/x", ["build/y/**"], True),
        (["build/x/*.sv"], "/p/build/x", ["build/x/old/**"], True),
    ],
)
def test_covers_honours_a_directory_exclude_for_patterns_with_explicit_components(patterns, path, exclude, expected):
    from zest.frontend import globbing

    assert globbing.covers(patterns, "/p", path, directory=True, exclude=exclude) is expected
