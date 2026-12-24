"""Canonical encoding of values and output locations (wiki Architecture §3, §4)."""

import enum
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from zest.core import encoding, locations
from zest.core.encoding import NotEncodable, encode


class Color(enum.Enum):
    RED = 1
    BLUE = 2


class Shade(enum.Enum):
    RED = 1


def test_equal_values_give_equal_bytes():
    assert encode(5).data == encode(5).data
    assert encode("a").data == encode("a").data
    assert encode([1, "a"]).data == encode([1, "a"]).data
    assert encode(Path("/a/b")).data == encode(Path("/a/b")).data


def test_values_of_different_types_differ():
    forms = [1, 1.0, True, "1", Path("/1"), None, [1], (1,), {1}, {1: 1}, Color.RED]
    datas = [encode(v).data for v in forms]
    assert len(set(datas)) == len(forms)


def test_a_path_and_a_string_with_the_same_text_differ():
    assert encode("/a").data != encode(Path("/a")).data


def test_a_relative_path_is_refused():
    with pytest.raises(NotEncodable, match="isn't absolute"):
        encode(Path("a"))


def test_lists_and_tuples_keep_their_order():
    assert encode([1, 2]).data != encode([2, 1]).data
    assert encode((1, 2)).data != encode((2, 1)).data
    assert encode([1, 2]).data != encode((1, 2)).data


def test_dict_and_set_order_doesnt_matter():
    assert encode({"a": 1, "b": 2}).data == encode({"b": 2, "a": 1}).data
    assert encode({"x", "y", "z"}).data == encode({"z", "y", "x"}).data
    assert encode({"a": 1}).data != encode({"a": 2}).data


def test_nested_structure_is_part_of_the_bytes():
    assert encode([[1], [2]]).data != encode([[1, 2]]).data
    assert encode(["ab", "c"]).data != encode(["a", "bc"]).data


def test_enums_are_class_and_member_name():
    e = encode(Color.RED)
    assert e.tag == f"enum:{Color.__module__}.Color"
    assert e.text == "RED"
    assert encode(Color.RED).data != encode(Color.BLUE).data
    assert encode(Color.RED).data != encode(Shade.RED).data


def test_floats_use_hex():
    assert encode(0.1).data == encode(0.1).data
    assert encode(0.0).data != encode(-0.0).data
    assert encode(2).data != encode(2.0).data


def test_text_is_the_display_form():
    assert encode(3).text == "3"
    assert encode(True).text == "true"
    assert encode(None).text == "none"
    assert encode("a b").text == "a b"
    assert encode([1, 2, 3]).text == "1,2,3"
    assert encode(Path("/x/y")).text == "/x/y"


def test_an_unsupported_type_is_refused_with_advice():
    with pytest.raises(NotEncodable, match="@parameter"):
        encode(object())


def test_a_parameter_value_is_its_argument_under_its_own_tag():
    arg = encode("small")
    value = encoding.encode_param("zest.zestfiles.x", "board", arg)
    assert value.tag == "param:zest.zestfiles.x::board"
    assert value.data != arg.data
    assert value.text == "small"
    other = encoding.encode_param("zest.zestfiles.y", "board", arg)
    assert other.data != value.data


def test_the_same_bytes_under_any_hash_seed():
    code = textwrap.dedent(
        """
        from zest.core.encoding import encode
        value = {"a": {"x", "y", "z", "w"}, "b": [{"q": 1, "r": 2}], "c": frozenset({"u", "v", "t"})}
        print(encode(value).data.hex())
        """
    )
    outputs = set()
    for seed in ("0", "1", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        done = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.add(done.stdout)
    assert len(outputs) == 1


# Locations


def _values(**named):
    return {name: encode(value) for name, value in named.items()}


def test_location_hash_is_12_hex_characters_and_fixed():
    values = _values(width=8, top="soc")
    h = locations.location_hash(values.items())
    assert re.fullmatch(r"[0-9a-f]{12}", h)
    assert h == locations.location_hash(reversed(list(values.items())))


def test_location_hash_changes_with_a_value():
    assert locations.location_hash(_values(width=8).items()) != locations.location_hash(_values(width=9).items())


def test_location_hash_ignores_unkeyed_values():
    a = _values(width=8, jobs=4)
    b = _values(width=8, jobs=16)
    assert locations.location_hash(a.items(), ["width"]) == locations.location_hash(b.items(), ["width"])
    assert locations.location_hash(a.items()) != locations.location_hash(b.items())


def test_a_path_counts_by_its_path():
    assert locations.location_hash(_values(p=Path("/a")).items()) != locations.location_hash(
        _values(p=Path("/b")).items()
    )


def test_default_location_is_absolute_and_has_the_task_name():
    where = locations.run_location("/proj/sub", "synth", None, _values(width=8), ["width"])
    assert os.path.isabs(where)
    assert where.startswith("/proj/sub/zest-out/synth/")
    assert re.fullmatch(r"[0-9a-f]{12}", where.rsplit("/", 1)[1])


def test_output_dir_setting_moves_the_default_location():
    where = locations.run_location("/proj", "synth", None, _values(width=8), ["width"], "build/out")
    assert where.startswith("/proj/build/out/synth/")


def test_a_template_names_values_and_covers_the_rest_in_hash():
    values = _values(seed=3, config="a")
    where = locations.run_location("/proj", "sim", ".build/sim/seed_{seed}/{hash}/", values, ["seed", "config"])
    rest = locations.location_hash([("config", values["config"])], ["config"])
    assert where == f"/proj/.build/sim/seed_3/{rest}"
    other = locations.run_location(
        "/proj",
        "sim",
        ".build/sim/seed_{seed}/{hash}/",
        _values(seed=3, config="b"),
        ["seed", "config"],
    )
    assert other != where


def test_a_template_with_an_unknown_name_is_an_error():
    with pytest.raises(Exception, match="isn't a parameter"):
        locations.run_location("/proj", "sim", "out/{nope}", _values(seed=3), ["seed"])


def test_a_stand_in_frames_its_digest_under_its_tag():
    one = encoding.unencodable("Opaque", b"d1")
    assert one.tag == "unencodable:Opaque" and one.data
    assert one != encoding.unencodable("Opaque", b"d2")
    assert one != encoding.unencodable("Other", b"d1")


def test_a_stand_in_with_no_digest_has_no_bytes():
    assert encoding.unencodable("Opaque").data == b""
