"""Zest's public API. Zestfiles import their declaration objects from here.

Only inert declaration objects load with it; `sh` and the runtime load on first use.
"""

import importlib

from zest._version import __version__
from zest.frontend.declarations import (
    Interactive,
    Out,
    Scratch,
    TaskFailed,
    Unkeyed,
    always,
    cached,
    choose,
    creates,
    each,
    hidden,
    modifies,
    needs,
    parameter,
    source,
    test,
)

__all__ = [
    "Interactive",
    "Out",
    "Scratch",
    "TaskFailed",
    "Unkeyed",
    "__version__",
    "always",
    "cached",
    "choose",
    "creates",
    "each",
    "hidden",
    "modifies",
    "needs",
    "parameter",
    "sh",
    "source",
    "test",
]


def __getattr__(name: str) -> object:
    if name == "sh":
        # Loaded on first use: zest.exec.sh imports subprocess and threading, which a Zestfile's top level avoids.
        value = importlib.import_module("zest.exec.sh").sh
        globals()["sh"] = value
        return value
    raise AttributeError(f"module 'zest' has no attribute {name!r}")
