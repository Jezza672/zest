"""Zest's public API. Zestfiles import their declaration objects from here.

Only inert declaration objects load with it; `sh` and the runtime load on first use.
"""

from zest._version import __version__
from zest.frontend.declarations import (
    Interactive,
    Out,
    Scratch,
    TaskFailed,
    Unkeyed,
    cached,
    choose,
    creates,
    each,
    hidden,
    needs,
    parameter,
    source,
)

__all__ = [
    "Interactive",
    "Out",
    "Scratch",
    "TaskFailed",
    "Unkeyed",
    "__version__",
    "cached",
    "choose",
    "creates",
    "each",
    "hidden",
    "needs",
    "parameter",
    "sh",
    "source",
]


def __getattr__(name: str):
    if name == "sh":
        import importlib

        value = importlib.import_module("zest.exec.sh").sh
        globals()["sh"] = value
        return value
    raise AttributeError(f"module 'zest' has no attribute {name!r}")
