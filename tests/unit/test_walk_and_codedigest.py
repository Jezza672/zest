"""The canonical walk of return values and the code digest of tasks (wiki Architecture §5, J21, J22)."""

import dataclasses
import pathlib

from zest.frontend import codedigest
from zest.frontend.walk import walk


@dataclasses.dataclass
class Point:
    x: int
    y: int


def digest(value, base="/base") -> bytes:
    return walk(value, base).digest


def test_equal_values_have_equal_digests_and_different_ones_differ():
    assert digest([1, "a"]) == digest([1, "a"])
    assert digest([1, "a"]) != digest(["a", 1])
    assert digest(1) != digest("1") != digest(b"1")
    assert digest(True) != digest(1)
    assert digest(None) != digest(0)


def test_sets_and_dicts_dont_depend_on_insertion_order():
    assert digest({"a", "b", "c"}) == digest({"c", "b", "a"})
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})
    assert digest({"a": 1}) != digest({"a": 2})
    assert digest({1, 2}) != digest([1, 2])


def test_dataclasses_are_walked_by_their_fields():
    assert digest(Point(1, 2)) == digest(Point(1, 2))
    assert digest(Point(1, 2)) != digest(Point(2, 1))
    assert digest(Point(1, 2)) != digest((1, 2))


def test_a_value_that_refers_to_itself_has_a_digest():
    loop: list = [1]
    loop.append(loop)
    assert isinstance(digest(loop), bytes)


def test_paths_are_collected_as_absolute_normalised_paths_in_order():
    value = {"a": [pathlib.Path("x/../y.txt"), pathlib.Path("/abs/z")], "b": pathlib.Path("y.txt")}
    walked = walk(value, "/base")
    assert walked.paths == ["/base/y.txt", "/abs/z"]


def test_a_relative_path_depends_on_the_directory_it_is_taken_against():
    assert digest(pathlib.Path("f"), "/one") != digest(pathlib.Path("f"), "/two")
    assert digest(pathlib.Path("/one/f"), "/x") == digest(pathlib.Path("f"), "/one")


def test_arbitrary_objects_are_walked_through_their_state():
    class Box:
        def __init__(self, v):
            self.v = v

    assert digest(Box(1)) == digest(Box(1))
    assert digest(Box(1)) != digest(Box(2))


# code digest ------------------------------------------------------------------------------------------------


def code_of(source: str, name: str, extra=()) -> bytes:
    namespace: dict = {}
    exec(compile(source, "/zf/Zestfile.py", "exec"), namespace)  # noqa: S102
    fn = namespace[name]
    return codedigest.task_code(None, fn, "/zf/Zestfile.py", source.encode(), extra).digest


BASE = '''
def helper(x):
    return x + 1

def other(x):
    return x * 2

def task(n):
    """Doc."""
    # a comment
    return helper(n)
'''


def test_comments_docstrings_and_formatting_dont_change_the_digest():
    reformatted = BASE.replace('"""Doc."""', '"""Another doc."""').replace("# a comment", "# something else")
    reformatted = reformatted.replace("return helper(n)", "return  helper( n )")
    assert code_of(BASE, "task") == code_of(reformatted, "task")


def test_a_changed_body_changes_the_digest():
    assert code_of(BASE, "task") != code_of(BASE.replace("return helper(n)", "return helper(n) + 1"), "task")


def test_a_helper_the_task_calls_counts_and_one_it_doesnt_call_doesnt():
    assert code_of(BASE, "task") != code_of(BASE.replace("x + 1", "x + 2"), "task")
    assert code_of(BASE, "task") == code_of(BASE.replace("x * 2", "x * 3"), "task")


def test_helpers_are_followed_transitively():
    source = BASE.replace("return x + 1", "return other(x)")
    assert code_of(source, "task") != code_of(source.replace("x * 2", "x * 3"), "task")


def test_extra_roots_count_as_referenced_functions():
    assert code_of(BASE, "task") == code_of(BASE.replace("x * 2", "x * 3"), "task")
    assert code_of(BASE, "task", ["other"]) != code_of(BASE.replace("x * 2", "x * 3"), "task", ["other"])


def test_the_digest_of_a_task_doesnt_depend_on_the_other_tasks_of_the_file():
    extra = BASE + "\ndef unrelated():\n    return 1\n"
    assert code_of(BASE, "task") == code_of(extra, "task")


def test_f_strings_with_values_passed_to_sh_are_found():
    source = 'def task(n):\n    sh(f"echo {n}")\n    sh(f"fixed")\n    sh("x")\n'
    info = codedigest.task_code(None, _fn(source, "task"), "/zf/Zestfile.py", source.encode())
    assert info.fstrings == (("/zf/Zestfile.py", 2),)


def test_f_strings_in_helpers_are_found_too():
    source = 'def helper(n):\n    sh(f"echo {n}")\n\ndef task(n):\n    helper(n)\n'
    info = codedigest.task_code(None, _fn(source, "task"), "/zf/Zestfile.py", source.encode())
    assert info.fstrings == (("/zf/Zestfile.py", 2),)


def test_the_analysis_is_memoised_by_the_digest_of_the_source(tmp_path):
    from zest.state.layout import create_root

    layout = create_root(str(tmp_path))
    first = codedigest.analysis_of(layout, BASE.encode())
    assert len(list((tmp_path / ".zest" / "code" / "digests").iterdir())) == 1
    assert codedigest.analysis_of(layout, BASE.encode()) == first


def _fn(source: str, name: str):
    namespace: dict = {}
    exec(compile(source, "/zf/Zestfile.py", "exec"), namespace)  # noqa: S102
    return namespace[name]


def test_the_digest_of_a_set_doesnt_depend_on_the_hash_seed():
    import os
    import subprocess
    import sys

    code = (
        "from zest.frontend.walk import walk\n"
        "print(walk({'alpha', 'beta', 'gamma', 'delta', 'omega'}).digest.hex())\n"
        "print(walk({frozenset({'a', 'b'}): {'x', 'y', 'z'}}).digest.hex())"
    )
    outputs = set()
    for seed in ("1", "2", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
        outputs.add(result.stdout)
    assert len(outputs) == 1


def test_the_digest_of_a_value_that_refers_to_itself_is_stable():
    def make() -> list:
        loop: list = [1]
        loop.append(loop)
        return loop

    assert digest(make()) == digest(make())


def test_a_decorator_or_annotation_doesnt_change_the_digest_of_the_body():
    plain = "def deco(f):\n    return f\n\ndef task(n):\n    return n + 1\n"
    decorated = "def deco(f):\n    return f\n\n@deco\ndef task(n: int) -> int:\n    return n + 1\n"
    assert code_of(plain, "task") == code_of(decorated, "task")


def test_a_zestfile_class_the_task_uses_counts():
    source = "class Config:\n    size = 1\n\ndef task():\n    return Config.size\n"
    assert code_of(source, "task") != code_of(source.replace("size = 1", "size = 2"), "task")


def test_a_module_level_constant_doesnt_count():
    source = "LIMIT = 1\n\ndef task():\n    return LIMIT\n"
    assert code_of(source, "task") == code_of(source.replace("LIMIT = 1", "LIMIT = 2"), "task")


def _unreadable(source: str, name: str):
    namespace: dict = {}
    exec(compile(source, "/nonexistent/zest-test.py", "exec"), namespace)  # noqa: S102
    return namespace[name]


def test_the_fallback_digest_is_deterministic_and_ignores_the_docstring():
    body = "    return [(lambda y: y + 1)(n), {'a', 'b'}]\n"
    one = _unreadable('def task(n):\n    """One."""\n' + body, "task")
    two = _unreadable('def task(n):\n    """Two, longer."""\n' + body, "task")
    changed = _unreadable('def task(n):\n    """One."""\n' + body.replace("y + 1", "y + 2"), "task")

    def digest_of(fn) -> bytes:
        return codedigest.task_code(None, fn).digest

    assert digest_of(one) == digest_of(two) == digest_of(_unreadable('def task(n):\n    """One."""\n' + body, "task"))
    assert digest_of(one) != digest_of(changed)
