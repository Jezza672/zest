"""Who owns a declaration object (J8, wiki Architecture §2).

The owner is the Zestfile whose module body is the nearest module-level frame on the stack when the object
is created. An object made at a plugin module's top level has no owner, even when a Zestfile's import
triggered it.
"""

import sys

PREFIX = "zest.zestfiles."


def current_owner(depth: int = 1) -> str | None:
    """The module name of the owning Zestfile, or None. `depth` is how many frames to skip first."""
    frame = sys._getframe(depth + 1)
    while frame is not None:
        if frame.f_code.co_name == "<module>":
            name = frame.f_globals.get("__name__", "")
            return name if name.startswith(PREFIX) else None
        frame = frame.f_back
    return None


def current_module(depth: int = 1) -> str | None:
    """The name of the module whose top-level code is the nearest module-level frame on the stack, or None.

    `depth` is how many frames to skip first.
    """
    frame = sys._getframe(depth + 1)
    while frame is not None:
        if frame.f_code.co_name == "<module>":
            return frame.f_globals.get("__name__")
        frame = frame.f_back
    return None
