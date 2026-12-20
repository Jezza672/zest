"""The keys and mapping of a fan-out (wiki Architecture §4, Expansion).

A key is a named tuple whose fields are the swept parameters. Its class is made from the field names and
served from this module by `__getattr__`, so a key pickles like any other value and unpickles in a worker or
a later invocation.
"""

from typing import Any, NamedTuple

_PREFIX = "Key"


def class_name(fields: tuple[str, ...]) -> str:
    """Name the key class for some fields.

    Args:
        fields: The swept parameter names.

    Returns:
        The class name, which encodes the field names.
    """
    return _PREFIX + "".join("_s" + f.replace("_", "_u") for f in fields)


def _fields(name: str) -> tuple[str, ...]:
    """Recover the field names from a key class name.

    Args:
        name: A name that `class_name` made.

    Returns:
        The field names.
    """
    parts = name[len(_PREFIX) :].split("_s")[1:]
    return tuple(p.replace("_u", "_") for p in parts)


def key_class(fields: tuple[str, ...]) -> type:
    """Find the named-tuple class for some fields, the same class every time.

    Args:
        fields: The swept parameter names.

    Returns:
        The class, whose instances are the keys of a fan-out.
    """
    name = class_name(fields)
    return globals().get(name) or __getattr__(name)


def __getattr__(name: str) -> type:
    """Make the key class that a name stands for, so that a pickled key finds its class when it is loaded.

    Args:
        name: The class name, as `class_name` makes it.

    Returns:
        The class, which is also stored in this module.

    Raises:
        AttributeError: The name isn't one that `class_name` makes.
    """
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
        """Look up a result by a plain value, as `runs[3]` does when one parameter is swept.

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
