"""Record readers return None for a missing, unparsable or other-version record and let bugs propagate."""

import json
import os
import struct

import pytest

from zest.frontend import codedigest
from zest.state import entries, history, manifests, records, usage
from zest.state.layout import create_root

PREFIX = struct.Struct(">4sHI")


@pytest.fixture
def layout(tmp_path):
    return create_root(str(tmp_path / "project"))


def write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


# the helper ----------------------------------------------------------------------------------------------


def test_open_record_is_none_for_a_missing_file_or_a_parent_that_is_a_file(tmp_path):
    assert records.open_record(str(tmp_path / "nope")) is None
    (tmp_path / "file").write_bytes(b"x")
    assert records.open_record(str(tmp_path / "file" / "child")) is None


def test_open_record_opens_an_existing_file(tmp_path):
    (tmp_path / "r").write_bytes(b"abc")
    f = records.open_record(str(tmp_path / "r"))
    assert f is not None
    with f:
        assert f.read() == b"abc"


@pytest.mark.parametrize("data", [b"", b"{", b"\xff\xfe\x00", b"[1]", b"3", b'{"format": 2}', b"{}"])
def test_parse_json_with_a_version_is_none_for_anything_but_that_version(data):
    assert records.parse_json(data, 1) is None


def test_parse_json_returns_the_object():
    assert records.parse_json(b'{"format": 1, "a": 2}', 1) == {"format": 1, "a": 2}
    assert records.parse_json(b'{"a": 2}') == {"a": 2}


def test_read_json_reads_a_record_of_the_version(tmp_path):
    path = str(tmp_path / "r")
    assert records.read_json(path, 1) is None
    write_bytes(path, b'{"format": 1}')
    assert records.read_json(path, 1) == {"format": 1}
    assert records.read_json(path, 2) is None


def test_read_framed_checks_prefix_magic_and_version(tmp_path):
    header = b'{"a": 1}'

    def read(data: bytes) -> dict | None:
        path = str(tmp_path / "f")
        write_bytes(path, data)
        with open(path, "rb") as f:
            return records.read_framed(f, PREFIX, b"ZENT", 1)

    assert read(PREFIX.pack(b"ZENT", 1, len(header)) + header) == {"a": 1}
    assert read(b"ZE") is None
    assert read(PREFIX.pack(b"XXXX", 1, len(header)) + header) is None
    assert read(PREFIX.pack(b"ZENT", 2, len(header)) + header) is None
    assert read(PREFIX.pack(b"ZENT", 1, 3) + b"{{{") is None


# entries -------------------------------------------------------------------------------------------------


def stored(layout) -> str:
    new = entries.NewEntry(
        task="t",
        task_id="tid",
        key="ab" * 32,
        values=(),
        result=b"r" * 32,
        duration=1.0,
        started=1.0,
        log=None,
        listings=(),
        value=b"v",
        paths=(),
        components={},
        outputs=(),
    )
    entries.store(layout, new)
    return entries.entry_path(layout, "tid", "ab" * 32)


def rewrite_header(path: str, change) -> None:
    with open(path, "rb") as f:
        data = f.read()
    _, _, length = PREFIX.unpack(data[: PREFIX.size])
    header = json.loads(data[PREFIX.size : PREFIX.size + length])
    change(header)
    new = json.dumps(header).encode()
    rest = data[PREFIX.size + length :]
    write_bytes(path, PREFIX.pack(b"ZENT", entries.VERSION, len(new)) + new + rest)


def test_entry_readers_say_none_for_a_missing_entry(layout):
    assert entries.read_header(layout, "tid", "ab" * 32) is None
    assert entries.read(layout, "tid", "ab" * 32) is None


@pytest.mark.parametrize(
    "damage",
    [
        lambda raw: b"",
        lambda raw: b"ZENT",
        lambda raw: b"\xff" * 64,
        lambda raw: PREFIX.pack(b"ZENT", entries.VERSION + 1, 2) + b"{}",
        lambda raw: PREFIX.pack(b"NOPE", entries.VERSION, 2) + b"{}",
        lambda raw: raw[: PREFIX.size + 3],
    ],
)
def test_entry_readers_say_none_for_bytes_that_are_not_an_entry_of_this_format(layout, damage):
    path = stored(layout)
    with open(path, "rb") as f:
        raw = f.read()
    write_bytes(path, damage(raw))
    assert entries.read_header(layout, "tid", "ab" * 32) is None
    assert entries.read(layout, "tid", "ab" * 32) is None


def test_a_header_without_a_field_is_a_bug_that_propagates(layout):
    path = stored(layout)
    rewrite_header(path, lambda raw: raw.pop("duration"))
    with pytest.raises(KeyError):
        entries.read_header(layout, "tid", "ab" * 32)
    with pytest.raises(KeyError):
        entries.read(layout, "tid", "ab" * 32)


def test_unchanged_is_false_for_a_gone_or_other_format_entry_and_true_for_the_same_one(layout):
    path = stored(layout)
    entry = entries.read(layout, "tid", "ab" * 32)
    assert entry is not None
    assert entries.unchanged(entry)
    write_bytes(path, b"garbage")
    assert not entries.unchanged(entry)
    os.unlink(path)
    assert not entries.unchanged(entry)


# manifests, history, usage, code digests -----------------------------------------------------------------


def test_manifest_reader(layout, tmp_path):
    location = str(tmp_path / "out")
    path = manifests.path_of(layout, location)
    assert manifests.read(layout, location) is None
    write_bytes(path, b"\xff{")
    assert manifests.read(layout, location) is None
    write_bytes(path, json.dumps({"format": manifests.FORMAT + 1}).encode())
    assert manifests.read(layout, location) is None
    write_bytes(path, json.dumps({"format": manifests.FORMAT}).encode())
    with pytest.raises(KeyError):
        manifests.read(layout, location)


def test_history_reader(layout):
    path = history.record_path(layout, "tid", "asg")
    assert history.read(layout, "tid", "asg") is None
    write_bytes(path, b"\xff{")
    assert history.read(layout, "tid", "asg") is None
    write_bytes(path, json.dumps({"format": history.FORMAT + 1}).encode())
    assert history.read(layout, "tid", "asg") is None
    write_bytes(path, json.dumps({"format": history.FORMAT}).encode())
    with pytest.raises(KeyError):
        history.read(layout, "tid", "asg")


def test_usage_reader(tmp_path):
    path = str(tmp_path / "u")
    assert usage.read(path) is None
    write_bytes(path, b"\xff{")
    assert usage.read(path) is None
    write_bytes(path, json.dumps({"format": usage.FORMAT + 1}).encode())
    assert usage.read(path) is None
    write_bytes(path, json.dumps({"format": usage.FORMAT}).encode())
    with pytest.raises(KeyError):
        usage.read(path)


def test_code_digest_loader():
    assert codedigest._load(b"") is None
    assert codedigest._load(b"\xff{") is None
    assert codedigest._load(json.dumps({"format": codedigest.FORMAT + 1}).encode()) is None
    with pytest.raises(KeyError):
        codedigest._load(json.dumps({"format": codedigest.FORMAT}).encode())


def test_an_entry_without_a_body_field_is_a_bug_that_propagates(layout):
    path = stored(layout)
    rewrite_header(path, lambda raw: raw.pop("sections"))
    assert entries.read_header(layout, "tid", "ab" * 32) is not None
    with pytest.raises(KeyError):
        entries.read(layout, "tid", "ab" * 32)


def test_an_entry_header_field_of_the_wrong_type_is_a_bug_that_propagates(layout):
    path = stored(layout)
    rewrite_header(path, lambda raw: raw.update(values=3))
    with pytest.raises(TypeError):
        entries.read_header(layout, "tid", "ab" * 32)


def test_a_record_field_of_the_wrong_type_is_a_bug_that_propagates(layout, tmp_path):
    location = str(tmp_path / "out")
    write_bytes(
        manifests.path_of(layout, location),
        json.dumps(
            {
                "format": manifests.FORMAT,
                "identity": "i",
                "state": "written",
                "run": "r",
                "task": "z:t",
                "entry": None,
                "values": 3,
                "files": {},
            }
        ).encode(),
    )
    with pytest.raises(TypeError):
        manifests.read(layout, location)
    path = str(tmp_path / "u")
    write_bytes(path, json.dumps({"format": usage.FORMAT, "invocation": "i", "used": 7, "stored": []}).encode())
    with pytest.raises(TypeError):
        usage.read(path)
    with pytest.raises(TypeError):
        codedigest._load(json.dumps({"format": codedigest.FORMAT, "nodes": {"1": 3}, "top": {}}).encode())
