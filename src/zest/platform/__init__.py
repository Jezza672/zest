"""Picks the platform adapter for `sys.platform`.

`adapter` is the module of the running platform. An operation the platform has no implementation of raises
`PlatformError` naming the platform and the operation. A platform that isn't Linux, macOS or Windows raises
`PlatformError` when this package is imported.
"""

import sys

__all__ = ["PlatformError", "adapter", "unsupported"]


class PlatformError(RuntimeError):
    """The platform, or an operation on it, isn't supported."""

    exit_code = 2


def unsupported(platform: str, operation: str) -> PlatformError:
    """The error for `operation` on `platform`, which has no implementation of it."""
    return PlatformError(f"{operation} isn't supported on {platform}")


if sys.platform.startswith("linux"):
    from zest.platform import linux as adapter
elif sys.platform == "darwin":
    from zest.platform import macos as adapter
elif sys.platform == "win32":
    from zest.platform import windows as adapter
else:
    raise PlatformError(
        f"zest doesn't support the platform `{sys.platform}`; it runs on Linux, macOS and Windows"
    )
