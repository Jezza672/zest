"""The header that starts every work stream: what `check_header` accepts and how it refuses the rest."""

import os

import pytest

from zest._version import __version__
from zest.exec import protocol
from zest.exec.protocol import HeaderError, check_header, header_line

ROOT = "/work/my project"
NOT_A_STREAM = "this isn't a Zest work stream"


def _line(*fields: bytes) -> bytes:
    return b"\t".join(fields) + b"\n"


def _fields(root: str = ROOT, protocol_number: str | None = None, version: str | None = None) -> list[bytes]:
    return [
        protocol.MARKER,
        (protocol_number or str(protocol.PROTOCOL)).encode(),
        (version or __version__).encode(),
        os.fsencode(root),
    ]


def test_a_header_line_is_accepted_for_its_own_root():
    check_header(header_line(ROOT), ROOT)


def test_a_header_line_without_its_newline_is_accepted():
    check_header(header_line(ROOT).rstrip(b"\n"), ROOT)


def test_a_root_that_isnt_valid_utf8_is_accepted_for_the_same_root():
    root = "/work/" + os.fsdecode(b"\xff")
    check_header(header_line(root), root)


@pytest.mark.parametrize(
    "line",
    [
        b"",
        b"\n",
        _line(b"NOPE", *_fields()[1:]),
        _line(*_fields()[:3]),
        _line(*_fields(), b"extra"),
        b"\xff\xfe\x00 binary\n",
    ],
    ids=["empty", "newline-only", "wrong-marker", "three-fields", "five-fields", "binary"],
)
def test_a_line_that_isnt_a_header_is_refused(line):
    with pytest.raises(HeaderError, match=NOT_A_STREAM):
        check_header(line, ROOT)


def test_another_protocol_is_refused_naming_both():
    with pytest.raises(HeaderError) as e:
        check_header(_line(*_fields(protocol_number="999")), ROOT)
    assert (
        str(e.value) == f"protocol 999 / Zest {__version__} sent to protocol {protocol.PROTOCOL} / Zest {__version__}"
    )


def test_another_version_is_refused_naming_both():
    with pytest.raises(HeaderError) as e:
        check_header(_line(*_fields(version="0.0.0-other")), ROOT)
    assert str(e.value) == (
        f"protocol {protocol.PROTOCOL} / Zest 0.0.0-other sent to protocol {protocol.PROTOCOL} / Zest {__version__}"
    )


def test_work_for_another_root_is_refused_naming_both():
    with pytest.raises(HeaderError) as e:
        check_header(header_line("/other"), ROOT)
    assert str(e.value) == f"work for /other sent to a worker for {ROOT}"
