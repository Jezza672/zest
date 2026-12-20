"""Component maps, key digests and their differences (wiki Architecture §5, J19)."""

from zest.core import keys
from zest.core.encoding import encode


def test_equal_maps_give_equal_keys_whatever_the_order():
    assert keys.key({"a": b"1", "b": b"2"}) == keys.key({"b": b"2", "a": b"1"})


def test_a_changed_value_a_changed_name_or_an_extra_component_changes_the_key():
    base = keys.key({"a": b"1"})
    assert keys.key({"a": b"2"}) != base
    assert keys.key({"b": b"1"}) != base
    assert keys.key({"a": b"1", "b": b""}) != base


def test_names_and_values_cant_be_confused_by_moving_the_boundary():
    assert keys.key({"ab": b"c"}) != keys.key({"a": b"bc"})


def test_diff_names_what_was_added_removed_and_changed():
    old = {"code": b"1", "param:width": b"8", "gone": b"x"}
    new = {"code": b"2", "param:width": b"8", "new": b"y"}
    changes = {c.name: c for c in keys.diff(old, new)}
    assert set(changes) == {"code", "gone", "new"}
    assert changes["code"] == keys.Change("code", keys.ChangeKind.CHANGED, b"1", b"2")
    assert changes["gone"].kind == keys.ChangeKind.REMOVED and changes["gone"].new is None
    assert changes["new"].kind == keys.ChangeKind.ADDED and changes["new"].old is None


def test_diff_of_equal_maps_is_empty():
    assert keys.diff({"a": b"1"}, {"a": b"1"}) == []


def test_diff_lists_changes_in_name_order():
    assert [c.name for c in keys.diff({}, {"b": b"", "a": b""})] == ["a", "b"]


def test_a_result_digest_depends_on_the_value_and_on_the_outputs():
    base = keys.result_digest(b"v", b"o")
    assert keys.result_digest(b"w", b"o") != base
    assert keys.result_digest(b"v", b"p") != base
    assert keys.result_digest(b"v", b"o") == base


def test_combine_keeps_order_and_boundaries():
    assert keys.combine([b"a", b"b"]) != keys.combine([b"b", b"a"])
    assert keys.combine([b"ab", b""]) != keys.combine([b"a", b"b"])


def test_the_assignment_digest_leaves_out_unkeyed_values():
    first = [("width", encode(8)), ("label", encode("one"))]
    second = [("width", encode(8)), ("label", encode("two"))]
    assert keys.assignment_digest(first, ["width"]) == keys.assignment_digest(second, ["width"])
    assert keys.assignment_digest(first, ["width", "label"]) != keys.assignment_digest(second, ["width", "label"])
    assert keys.assignment_digest(first, ["width"]) != keys.assignment_digest([("width", encode(9))], ["width"])
