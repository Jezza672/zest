"""The canonical walk of a return value (wiki Architecture §5, J21).

The digest of a value doesn't depend on the process that made it: containers are visited in order, sets and
dicts in an order independent of hashing, dataclasses by their fields and other objects through the pickle
reduce protocol. The same walk collects every `Path` the value holds, as an absolute normalised path, so that
a dependant's key can include their contents.
"""

import dataclasses
import enum
import hashlib
import os
import pathlib
import types
from typing import NamedTuple


class Walked(NamedTuple):
    """The digest of a value and the absolute paths it holds.

    Attributes:
        digest: The canonical digest of the value.
        paths: The `Path`s in the value, in order of first appearance.
    """

    digest: bytes
    paths: list[str]


def walk(value: object, base: str = "") -> Walked:
    """The digest of `value` and the `Path`s inside it, in order of first appearance.

    A relative `Path` is taken against `base`, the directory the code that made the value ran in.
    """
    paths: list[str] = []
    digest = _Walker(base, paths).digest(value)
    return Walked(digest, list(dict.fromkeys(paths)))


def _h(*parts: bytes) -> bytes:
    h = hashlib.sha256()
    for part in parts:
        h.update(len(part).to_bytes(8, "big"))
        h.update(part)
    return h.digest()


def _name(obj: object) -> bytes:
    module = getattr(obj, "__module__", None) or ""
    qualname = getattr(obj, "__qualname__", None) or getattr(obj, "__name__", None) or type(obj).__name__
    return f"{module}.{qualname}".encode()


_EXACT = (bool, int, float, str, bytes, bytearray)


def _plain(v: object) -> bytes | None:
    """The digest of a bool, number, string or bytes value, or None for anything else."""
    if isinstance(v, bool):
        return _h(b"bool", b"1" if v else b"0")
    if isinstance(v, int):
        return _h(b"int", str(int(v)).encode())
    if isinstance(v, float):
        return _h(b"float", float(v).hex().encode())
    if isinstance(v, str):
        return _h(b"str", str(v).encode("utf-8", "surrogateescape"))
    if isinstance(v, (bytes, bytearray)):
        return _h(b"bytes", bytes(v))
    return None


class _Walker:
    def __init__(self, base: str, paths: list[str]) -> None:
        self.base = base
        self.paths = paths
        self._open: dict[int, int] = {}  # objects being walked -> their depth, to see a cycle
        self._keep: list[object] = []

    def digest(self, v: object) -> bytes:
        if v is None:
            return _h(b"none")
        if isinstance(v, pathlib.Path):
            absolute = os.path.normpath(os.path.join(self.base, v))
            self.paths.append(absolute)
            return _h(b"path", absolute.encode("utf-8", "surrogateescape"))
        if isinstance(v, pathlib.PurePath):
            return _h(b"purepath", type(v).__name__.encode(), str(v).encode("utf-8", "surrogateescape"))
        if isinstance(v, enum.Enum):
            return _h(b"enum", _name(type(v)), v.name.encode())
        if isinstance(v, (type, types.FunctionType, types.BuiltinFunctionType)):
            return _h(b"global", _name(v))
        plain = _plain(v)
        if plain is not None:
            return plain if type(v) in _EXACT else _h(b"subclass", _name(type(v)), plain)
        return self._container(v)

    def _container(self, v: object) -> bytes:
        ident = id(v)
        if ident in self._open:
            return _h(b"cycle", str(self._open[ident]).encode())
        self._open[ident] = len(self._open)
        self._keep.append(v)
        try:
            return self._structure(v)
        finally:
            del self._open[ident]

    def _structure(self, v: object) -> bytes:
        if isinstance(v, (list, tuple)):
            kind = b"list" if type(v) is list else b"tuple" if type(v) is tuple else b"seq:" + _name(type(v))
            return _h(kind, *(self.digest(x) for x in v))
        if isinstance(v, (set, frozenset)):
            return _h(b"set", *sorted(self.digest(x) for x in v))
        if isinstance(v, dict):
            pairs = sorted(_h(self.digest(k), self.digest(x)) for k, x in v.items())
            return _h(b"dict" if type(v) is dict else b"map:" + _name(type(v)), *pairs)
        if isinstance(v, range):
            return _h(b"range", *(str(n).encode() for n in (v.start, v.stop, v.step)))
        if dataclasses.is_dataclass(v) and not isinstance(v, type):
            fields = [_h(f.name.encode(), self.digest(getattr(v, f.name, None))) for f in dataclasses.fields(v)]
            return _h(b"dataclass", _name(type(v)), *fields)
        return self._reduced(v)

    def _reduced(self, v: object) -> bytes:
        try:
            reduced = v.__reduce_ex__(4)
        except Exception:  # noqa: BLE001 -- an object that can't be reduced is known by its type
            return _h(b"object", _name(type(v)))
        if isinstance(reduced, str):
            return _h(b"global", reduced.encode())
        parts = [b"reduce"]
        constructor, args = reduced[0], reduced[1] if len(reduced) > 1 else ()
        parts.append(self.digest(constructor))
        parts.append(self.digest(tuple(args)))
        if len(reduced) > 2 and reduced[2] is not None:
            parts.append(_h(b"state", self.digest(reduced[2])))
        if len(reduced) > 3 and reduced[3] is not None:
            parts.append(_h(b"items", *(self.digest(x) for x in reduced[3])))
        if len(reduced) > 4 and reduced[4] is not None:
            parts.append(_h(b"pairs", *sorted(_h(self.digest(k), self.digest(x)) for k, x in reduced[4])))
        return _h(*parts)
