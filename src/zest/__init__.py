"""Zest's public API. Zestfiles import their declaration objects from here.

Only inert declaration objects load with it; `sh` and the runtime load on first use.

Examples:
    ```python
    from pathlib import Path

    from zest import Out, needs, sh

    def generate(*, out: Out) -> Path:
        path = out / "name.txt"
        path.write_text("John")
        return path

    def greet(name_file=needs(generate)):
        sh(t"echo hello, {name_file.read_text()}!")
    ```

See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md.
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
    executor,
    hidden,
    interactive,
    mark,
    modifies,
    needs,
    parameter,
    pools,
    presets,
    runs_on,
    settings,
    source,
    test,
    uses,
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
    "executor",
    "hidden",
    "include",
    "interactive",
    "mark",
    "modifies",
    "needs",
    "parameter",
    "pools",
    "presets",
    "runs_on",
    "settings",
    "sh",
    "source",
    "test",
    "uses",
]


def __getattr__(name: str) -> object:
    """Load `sh` and `include` on first use.

    Args:
        name: The attribute a caller asked for.

    Returns:
        The `sh` or `include` function, which is also stored in the module so later lookups skip this function.

    Raises:
        AttributeError: `name` isn't `sh` or `include`.
    """
    if name == "sh":
        # Loaded on first use: zest.exec.sh imports subprocess and threading, which a Zestfile's top level avoids.
        value = importlib.import_module("zest.exec.sh").sh
        globals()["sh"] = value
        return value
    if name == "include":
        # Loaded on first use: zest.frontend.loader imports tomllib, datetime, importlib.machinery and the Zestfile
        # import hook, which a Zestfile that doesn't call `include` doesn't need.
        value = importlib.import_module("zest.frontend.loader").include
        globals()["include"] = value
        return value
    raise AttributeError(f"module 'zest' has no attribute {name!r}")
