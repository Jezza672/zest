"""The keys and mapping of a fan-out (wiki Architecture §4, Expansion).

A key is a named tuple whose fields are the swept parameters. Its class is made from the field names and
served from this module by `__getattr__`, so a key pickles like any other value and unpickles in a worker or
a later invocation.
"""

from typing import Any, NamedTuple

_PREFIX = "Key"


def class_name(fields: tuple[str, ...]) -> str:
    """The name that stands for a key class with these fields."""
    return _PREFIX + "".join("_s" + f.replace("_", "_u") for f in fields)


def _fields(name: str) -> tuple[str, ...]:
    parts = name[len(_PREFIX) :].split("_s")[1:]
    return tuple(p.replace("_u", "_") for p in parts)


def key_class(fields: tuple[str, ...]) -> type:
    """The named-tuple class for `fields`, the same class every time."""
    name = class_name(fields)
    return globals().get(name) or __getattr__(name)


def __getattr__(name: str) -> type:
    if name.startswith(_PREFIX + "_s"):
        # The field names are known only at run time, which the checker can't follow.
        cls = NamedTuple(name, [(field, Any) for field in _fields(name)])  # ty: ignore[invalid-named-tuple]
        cls.__module__ = __name__
        globals()[name] = cls
        return cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class PointMap(dict):
    """The mapping a task receives from a fan-out: keys are named tuples, in sweep order.

    A result is also found by the plain value when one parameter is swept, `runs[3]`, and by a plain tuple
    when several are, `runs[3, "small"]`.
    """

    def __missing__(self, key: object) -> object:
        """Looks up a result by a plain value, as `runs[3]` does when one parameter is swept.

        Args:
            key: A key that isn't in the mapping. A value that isn't a tuple is looked up as the one-element tuple.

        Returns:
            The result stored under the one-element tuple of `key`.

        Raises:
            KeyError: No result is stored under `key`.
        """
        if not isinstance(key, tuple):
            try:
                return dict.__getitem__(self, (key,))
            except KeyError:
                raise KeyError(key) from None
        raise KeyError(key)
