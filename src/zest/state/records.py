"""Reads the records Zest keeps under `.zest/`, and tells a record that isn't there from a bug.

The record formats are described in wiki Implementation, *Which are versioned*.

A reader of a record treats three cases as "no record": the file is missing, its bytes don't parse, or it has
another format version. Everything else is a failure the reader doesn't hide. A key a record of the right
format lacks, or a value of the wrong type, raises `KeyError` or `TypeError` in the reader, because the code
that wrote the record and the code that reads it disagree.
"""

import json
import struct
from typing import BinaryIO


def open_record(path: str) -> BinaryIO | None:
    """Open the record at `path` for reading.

    Args:
        path: The record's file.

    Returns:
        The open file, or None when there is no such file or a parent of it isn't a directory.
    """
    try:
        return open(path, "rb")
    except FileNotFoundError, NotADirectoryError:
        return None


def parse_json(data: bytes, version: int | None = None) -> dict | None:
    """Parse the bytes of a JSON record.

    Args:
        data: The record's bytes.
        version: The format version the record has to name under `"format"`. None for a record that doesn't
            carry one.

    Returns:
        The record's object, or None when the bytes aren't JSON, aren't an object, or name another format.
    """
    try:
        raw = json.loads(data)
    except json.JSONDecodeError, UnicodeDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    if version is not None and raw.get("format") != version:
        return None
    return raw


def read_json(path: str, version: int) -> dict | None:
    """Read a JSON record that carries its format version under `"format"`.

    Args:
        path: The record's file.
        version: The format version the reader understands.

    Returns:
        The record's object, or None when the file is missing, doesn't parse or has another version.
    """
    f = open_record(path)
    if f is None:
        return None
    with f:
        return parse_json(f.read(), version)


def read_framed(f: BinaryIO, prefix: struct.Struct, magic: bytes, version: int) -> dict | None:
    """Read the header of a record that starts with a binary prefix, then a JSON header.

    The prefix packs the magic bytes, the format version and the length of the header, in that order. The
    file is left positioned after the header.

    Args:
        f: The open record, at its start.
        prefix: The layout of the prefix.
        magic: The magic bytes the record starts with.
        version: The format version the reader understands.

    Returns:
        The header's object, or None when the prefix is short, names another magic or version, or the header
        doesn't parse.
    """
    packed = f.read(prefix.size)
    if len(packed) < prefix.size:
        return None
    found_magic, found_version, length = prefix.unpack(packed)
    if found_magic != magic or found_version != version:
        return None
    return parse_json(f.read(length))
