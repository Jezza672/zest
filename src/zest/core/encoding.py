"""Canonical encoding of parameter values (wiki Architecture §3).

The core receives every value as an `Encoded`: a tag, canonical bytes and a display text. Equal values give
equal bytes, in any process and under any `PYTHONHASHSEED`, and values of different types give different
bytes: `1`, `1.0`, `True`, `"1"` and `Path("1")` are all distinct.

The bytes are tagged and length-prefixed. Integers are decimal, floats use `float.hex`, strings are UTF-8,
a `Path` is absolute and has its own tag, lists and tuples keep their order, dicts and sets are sorted by
the encodings of their keys or elements, and an `Enum` is its class and member name.
"""

import enum
import os
from pathlib import PurePath
from typing import NamedTuple

from zest.core.errors import UsageError


class Encoded(NamedTuple):
    """A parameter value in a form that can be hashed and shown."""

    tag: str
    """The type of the value.

    One of `"none"`, `"bool"`, `"int"`, `"float"`, `"str"`, `"path"`, `"list"`, `"tuple"`, `"dict"`, `"set"`,
    `"enum:<module>.<qualname>"`, `"param:<owner>::<name>"` or `"unencodable:<type>"`.
    """
    data: bytes
    """The canonical bytes, tag included, so equal bytes mean equal values."""
    text: str
    """The display form that templates, `--help`, `--where` and rerun commands show."""


class NotEncodable(UsageError):
    """A value has a type that has no canonical encoding."""


def _frame(tag: str, payload: bytes) -> bytes:
    """Prefix a payload with its tag and lengths, so that different values give different bytes.

    Args:
        tag: The value's type tag.
        payload: The bytes of the value.

    Returns:
        The tag's length, the tag, the payload's length and the payload.
    """
    name = tag.encode()
    return len(name).to_bytes(4, "big") + name + len(payload).to_bytes(8, "big") + payload


def _make(tag: str, payload: bytes, text: str) -> Encoded:
    """Build an `Encoded` from a tag, payload and display text.

    Args:
        tag: The value's type tag.
        payload: The bytes of the value, before framing.
        text: The display form.

    Returns:
        The `Encoded` whose bytes are the framed payload.
    """
    return Encoded(tag, _frame(tag, payload), text)


def _items(encoded: list[Encoded]) -> bytes:
    """Build the payload of a collection.

    Args:
        encoded: The encoded items, in the order they are kept.

    Returns:
        The item count, then each item's framed bytes.
    """
    return len(encoded).to_bytes(8, "big") + b"".join(e.data for e in encoded)


def _quote(e: Encoded) -> str:
    """Spell an item inside a set or dict for display, with a string in quotes.

    Args:
        e: The encoded item.

    Returns:
        The item's display text, quoted when the item is a string.
    """
    return repr(e.text) if e.tag == "str" else e.text


def encode(value: object) -> Encoded:
    """Encode a parameter value in the canonical form that is hashed into keys and shown to the user.

    Supported: `None`, `bool`, `int`, `float`, `str`, absolute `PurePath`s, `Enum` members, and lists,
    tuples, dicts and sets of those.

    Args:
        value: The value to encode.

    Returns:
        The tag, the canonical bytes and the display text.

    Raises:
        NotEncodable: `value` has any other type, or is a relative path.
    """
    if value is None:
        return _make("none", b"", "none")
    if isinstance(value, enum.Enum):
        cls = type(value)
        return _make(f"enum:{cls.__module__}.{cls.__qualname__}", value.name.encode(), value.name)
    if isinstance(value, bool):
        return _make("bool", b"1" if value else b"0", "true" if value else "false")
    if isinstance(value, int):
        return _make("int", str(int(value)).encode(), str(int(value)))
    if isinstance(value, float):
        return _make("float", float(value).hex().encode(), repr(float(value)))
    if isinstance(value, str):
        return _make("str", value.encode("utf-8", "surrogateescape"), value)
    if isinstance(value, PurePath):
        text = os.fspath(value)
        if not os.path.isabs(text):
            raise NotEncodable(f"the path `{text}` isn't absolute, so it can't be part of a cache key")
        return _make("path", text.encode("utf-8", "surrogateescape"), text)
    if isinstance(value, (list, tuple)):
        parts = [encode(v) for v in value]
        tag = "list" if isinstance(value, list) else "tuple"
        return _make(tag, _items(parts), ",".join(p.text for p in parts))
    if isinstance(value, (set, frozenset)):
        parts = sorted((encode(v) for v in value), key=lambda e: e.data)
        return _make("set", _items(parts), "{" + ", ".join(_quote(p) for p in parts) + "}")
    if isinstance(value, dict):
        pairs = sorted(
            ((encode(k), encode(v)) for k, v in value.items()),
            key=lambda kv: kv[0].data,
        )
        flat = [part for pair in pairs for part in pair]
        shown = ", ".join(f"{_quote(k)}: {_quote(v)}" for k, v in pairs)
        return _make("dict", _items(flat), "{" + shown + "}")
    raise NotEncodable(
        f"a value of type `{type(value).__name__}` can't be part of a cache key. "
        "Use a str, number, bool, Path, Enum or a list, tuple, dict or set of those, or define a `@parameter`"
    )


def param_tag(owner: str, name: str) -> str:
    """Build the tag of the value of a `@parameter`.

    Args:
        owner: The module name of the Zestfile that defines the parameter.
        name: The parameter's name.

    Returns:
        The tag, `param:<owner>::<name>`.
    """
    return f"param:{owner}::{name}"


def encode_param(owner: str, name: str, argument: Encoded) -> Encoded:
    """Encode the value of a `@parameter`, which is the argument its function takes under the parameter's tag.

    Args:
        owner: The module name of the Zestfile that defines the parameter.
        name: The parameter's name.
        argument: The encoded argument the parameter's function receives.

    Returns:
        The argument's bytes framed under the parameter's tag, with the argument's display text.
    """
    tag = param_tag(owner, name)
    return Encoded(tag, _frame(tag, argument.data), argument.text)


def unencodable(type_name: str, digest: bytes = b"") -> Encoded:
    """Make a stand-in for a value that has no canonical encoding.

    Args:
        type_name: The name of the value's type, for display.
        digest: A digest of the value's pickle; empty when the value can't be pickled.

    Returns:
        An `Encoded` with the tag `unencodable:<type_name>`. Its bytes frame `digest`, so two values of one type
        stand for the same thing only when their pickles match. It has no bytes when `digest` is empty, and
        then it can't be part of a key.
    """
    tag = f"unencodable:{type_name}"
    return Encoded(tag, _frame(tag, digest) if digest else b"", f"<{type_name}>")


def paths_in(encoded: Encoded) -> list[str]:
    """List the paths a value holds, in order.

    That is the value itself when it is a `Path`, and every `Path` inside a list, tuple, set or dict (keys
    included) or behind a `@parameter`.

    Args:
        encoded: The encoded value.

    Returns:
        The absolute paths, in the order they occur in the value; empty when it holds none.
    """
    found: list[str] = []
    _collect(encoded.data, found)
    return found


def _collect(data: bytes, found: list[str]) -> None:
    """Add the paths in a framed value to a list, descending into collections.

    Args:
        data: The framed bytes of a value.
        found: The list to append to.
    """
    taglen = int.from_bytes(data[:4], "big")
    tag = data[4 : 4 + taglen].decode()
    start = 4 + taglen + 8
    payload = data[start:]
    if tag == "path":
        found.append(payload.decode("utf-8", "surrogateescape"))
    elif tag.startswith("param:"):
        _collect(payload, found)
    elif tag in ("list", "tuple", "set", "dict"):
        count = int.from_bytes(payload[:8], "big")
        at = 8
        for _ in range(count):
            size = 4 + int.from_bytes(payload[at : at + 4], "big")
            size += 8 + int.from_bytes(payload[at + size : at + size + 8], "big")
            _collect(payload[at : at + size], found)
            at += size
