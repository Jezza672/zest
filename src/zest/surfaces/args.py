"""Classifying command-line tokens by shape. Pure: no files, no Zestfiles."""

import re

from zest.core.errors import UsageError

# flag -> (key, takes a value)
FLAGS: dict[str, tuple[str, bool]] = {
    "--help": ("help", False),
    "-h": ("help", False),
    "--version": ("version", False),
    "--list": ("list", False),
    "--all": ("all", False),
    "--plan": ("plan", False),
    "--why": ("why", False),
    "--log": ("log", False),
    "--where": ("where", False),
    "--what": ("what", True),
    "--rerun": ("rerun", False),
    "--keep-going": ("keep_going", False),
    "-k": ("keep_going", False),
    "-j": ("jobs", True),
    "--on": ("on", True),
    "--preset": ("preset", True),
    "--force": ("force", False),
    "--cache": ("cache", False),
    "--clear": ("clear", False),
    "-C": ("directory", True),
    "--completions": ("completions", True),
}

_KEY_VALUE = re.compile(r"^[A-Za-z_][\w.\-]*=")


class Args:
    """A parsed command line."""

    __slots__ = ("flags", "passthrough", "tasks", "values")

    def __init__(self) -> None:
        self.flags: dict[str, str | bool] = {}
        self.tasks: list[tuple[str | None, str]] = []  # (path or None, task name)
        self.values: list[tuple[str, str]] = []  # key=value, the key possibly prefixed
        self.passthrough: list[str] = []

    def flag(self, key: str) -> bool:
        """Whether a flag was given.

        Args:
            key: The flag's key in `FLAGS`.

        Returns:
            True when the flag is given. A flag given an empty value counts as not given.
        """
        return bool(self.flags.get(key, False))

    def value(self, key: str) -> str | None:
        """The text a flag was given.

        Args:
            key: The flag's key in `FLAGS`.

        Returns:
            The text of a flag that takes a value, or of `--rerun` given names. None when the flag isn't
            given, or is given without a value.
        """
        found = self.flags.get(key)
        return found if isinstance(found, str) and found else None


def classify(token: str) -> str:
    """'flag', 'value' (`key=value`), 'path-task' (`path:task`) or 'task'."""
    if token.startswith("-") and len(token) > 1:
        return "flag"
    if _KEY_VALUE.match(token):
        return "value"
    if ":" in token:
        return "path-task"
    return "task"


def parse(argv: list[str]) -> Args:
    args = Args()
    i = 0
    while i < len(argv):
        token = argv[i]
        i += 1
        if token == "--":
            args.passthrough = list(argv[i:])
            break
        kind = classify(token)
        if kind == "flag":
            name, eq, inline = token.partition("=")
            if name == "--rerun":
                args.flags["rerun"] = inline if eq else True
                continue
            if name not in FLAGS:
                raise UsageError(f"unknown flag `{name}`\nrun `zest --help` to see the flags")
            key, takes_value = FLAGS[name]
            if not takes_value:
                if eq:
                    raise UsageError(f"`{name}` doesn't take a value")
                args.flags[key] = True
            elif eq:
                args.flags[key] = inline
            elif i < len(argv):
                args.flags[key] = argv[i]
                i += 1
            else:
                raise UsageError(f"`{name}` needs a value")
        elif kind == "value":
            key, _, value = token.partition("=")
            args.values.append((key, value))
        elif kind == "path-task":
            path, _, name = token.rpartition(":")
            args.tasks.append((path, name))
        else:
            args.tasks.append((None, token))
    return args
