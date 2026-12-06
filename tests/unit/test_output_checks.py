"""The path trie, the checks of writes and reads, template rendering and path extraction (architecture.md §4)."""

from pathlib import Path

import pytest

from zest.core import ir
from zest.core.check import (
    ERRORS_SHOWN,
    READER_SOURCE,
    READER_STATIC,
    AccessSet,
    RunPaths,
    check_access,
    format_errors,
    static_source_conflict,
)
from zest.core.encoding import encode, encode_param, paths_in
from zest.core.errors import CheckError, UsageError
from zest.core.expand import Deferred, Edge, Graph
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


def _run(rid, writes=(), reads=(), kind=0, task="t", values=(), name=None):
    """A run labelled `name (block=<rid>)`, as a run of a task with a value is."""
    return RunPaths(rid, f"{name or rid} (block={rid})", name or rid, task, tuple(writes), tuple(reads), kind, values)


def test_two_runs_writing_one_path_name_it():
    errors = check_access(Graph(), [_run("a", [ir.Write("/p/out", 0)]), _run("b", [ir.Write("/p/out", 0)])])
    assert len(errors) == 1
    assert "/p/out" in str(errors[0])


def test_nested_writes_conflict():
    errors = check_access(Graph(), [_run("a", [ir.Write("/p/out", 0)]), _run("b", [ir.Write("/p/out/x.h", 1)])])
    assert len(errors) == 1
    assert "/p/out/x.h" in str(errors[0])
    assert "which is inside `/p/out`, a path that `a (block=a)` writes" in str(errors[0])


def test_one_run_may_write_inside_its_own_directory():
    assert check_access(Graph(), [_run("a", [ir.Write("/p/out", 0), ir.Write("/p/out/x", 1)])]) == []


def test_hash_clash_wording():
    one = _run("a", [ir.Write("/p/h", 0, True)], values=(("n", b"1"),))
    two = _run("b", [ir.Write("/p/h", 0, True)], values=(("n", b"2"),))
    (error,) = check_access(Graph(), [one, two])
    assert "hash clash" in str(error)


def test_runs_that_differ_only_in_unkeyed_values_say_so():
    one = _run("a", [ir.Write("/p/h", 0, True)], values=(("n", b"1"),))
    two = _run("b", [ir.Write("/p/h", 0, True)], values=(("n", b"1"),))
    (error,) = check_access(Graph(), [one, two])
    assert "Unkeyed" in str(error)
    assert "hash clash" not in str(error)


def test_template_runs_sharing_a_directory_are_not_a_hash_clash():
    one = _run("a", [ir.Write("/p/s", 0)], values=(("n", b"1"),))
    two = _run("b", [ir.Write("/p/s", 0)], values=(("n", b"2"),))
    (error,) = check_access(Graph(), [one, two])
    assert "hash clash" not in str(error)
    assert "/p/s" in str(error)


def test_read_of_a_write_without_a_path_is_an_error():
    writer = _run("w", [ir.Write("/p/gen/regs.h", 1)], name="writer")
    reader = _run("r", reads=["/p/gen/regs.h"], name="reader")
    (error,) = check_access(Graph(), [writer, reader])
    assert "/p/gen/regs.h" in str(error)
    assert "needs(writer)" in str(error)
    assert "needs(writer (" not in str(error)
    assert "to `reader`" in str(error)


def test_read_inside_a_written_directory_is_an_error():
    writer = _run("w", [ir.Write("/p/out", 0)])
    reader = _run("r", reads=["/p/out/file.txt"])
    assert len(check_access(Graph(), [writer, reader])) == 1


@pytest.mark.parametrize("edges", [[("r", "w")], [("w", "r")], [("r", "m"), ("m", "w")]])
def test_a_path_in_either_direction_orders_them(edges):
    writer = _run("w", [ir.Write("/p/x", 1)])
    reader = _run("r", reads=["/p/x"])
    assert check_access(_graph(*edges), [writer, reader]) == []


def test_a_run_reading_its_own_write_is_fine():
    assert check_access(Graph(), [_run("a", [ir.Write("/p/x", 1)], reads=["/p/x"])]) == []


def test_unrelated_read_is_fine():
    assert check_access(Graph(), [_run("w", [ir.Write("/p/x", 1)]), _run("r", reads=["/p/y"])]) == []


def test_static_source_error_names_the_path_and_the_way_out():
    access = AccessSet(Graph())
    assert access.add_writes(_run("w", [ir.Write("/p/gen/a.h", 1)], name="regs")) == []
    (error,) = access.add_reads(_run("s", reads=["/p/gen/a.h"], kind=READER_STATIC, name="source('gen/*.h')"))
    msg = str(error)
    assert "/p/gen/a.h" in msg
    assert "@source" in msg
    assert "needs(regs)" in msg
    assert "needs(regs (" not in msg


def test_a_source_ordered_after_the_task_is_fine():
    access = AccessSet(_graph(("s", "w")))
    access.add_writes(_run("w", [ir.Write("/p/gen/a.h", 1)]))
    assert access.add_reads(_run("s", reads=["/p/gen/a.h"], kind=READER_SOURCE)) == []


def test_a_write_added_later_is_checked_against_recorded_reads():
    access = AccessSet(Graph())
    access.add_reads(_run("s", reads=["/p/gen/a.h"], kind=READER_SOURCE))
    (error,) = access.add_writes(_run("w", [ir.Write("/p/gen/a.h", 1)]))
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
    writer = _run("w", [ir.Write("/p/x", 1)])
    reader = _run("r", reads=["/p/x"])
    assert check_access(graph, [writer, reader]) == []


def test_without_the_deferred_edge_the_same_runs_conflict():
    writer = _run("w", [ir.Write("/p/x", 1)])
    reader = _run("r", reads=["/p/x"])
    assert len(check_access(Graph(), [writer, reader])) == 1


def test_forgetting_a_run_takes_its_writes_and_reads_out_of_the_set():
    access = AccessSet(Graph())
    access.add_writes(_run("a", [ir.Write("/p/x", 1)]))
    access.add_reads(_run("a", reads=["/p/y"]))
    access.forget(["a"])
    assert access.add_writes(_run("b", [ir.Write("/p/x", 1)])) == []
    assert access.add_reads(_run("c", reads=["/p/x"])) != []
    assert access.add_writes(_run("d", [ir.Write("/p/y", 1)])) == []


def test_forgetting_one_run_keeps_the_others():
    access = AccessSet(Graph())
    access.add_writes(_run("a", [ir.Write("/p/x", 1)]))
    access.add_writes(_run("b", [ir.Write("/p/z", 1)]))
    access.forget(["a"])
    assert len(access.add_writes(_run("c", [ir.Write("/p/z", 1)]))) == 1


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
    writer = _run("w", [ir.Write("/p/gen/a.h", 1)], name="regs")
    source = _run("s", name="source('gen/*.h')")
    error = static_source_conflict(source, "/p/gen/a.h", writer, writer.writes[0])
    assert "needs(regs)" in str(error)
    assert "needs(regs (" not in str(error)
    assert "@source" in str(error)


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
    assert check_access(Graph(), [_run("a", [ir.Write("/p/x", 1)])], access) == []
    assert len(access.add_writes(_run("b", [ir.Write("/p/x", 1)]))) == 1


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
