"""The files a static source names (architecture.md §2, docs/Zestfiles.md `# Sources`).

A pattern is a `str` or a `Path`. A `Path` is always one file name. A `str` without `*` or `?` is a file
name too; otherwise it is a glob, whose wildcards are `*` (any characters in one name), `?` (one character)
and `**` (any number of directories). Names are compared exactly, in every part of a pattern, on every
platform, and patterns use `/` only. Zest reads the directories itself, so what is listed doesn't depend on
the platform's own matching rules.
"""

import os
import re
from collections.abc import Iterator, Sequence
from pathlib import Path

WILDCARDS = "*?"
SKIPPED_DIRECTORIES = ("zest-out",)  # `**` doesn't enter these or any directory whose name starts with `.`


class PatternError(Exception):
    """A name or glob that can't be a static source."""


class EvaluationError(Exception):
    """A static source that can't be evaluated: a name that isn't a file, or a glob that matches nothing."""


def is_glob(pattern: str | os.PathLike[str]) -> bool:
    """Whether a pattern is a glob: a `str` with a wildcard."""
    return isinstance(pattern, str) and any(c in pattern for c in WILDCARDS)


def shape_error(pattern: object) -> str | None:
    """Why `pattern` isn't a valid argument of `source(...)`, or None when it is."""
    if isinstance(pattern, os.PathLike):
        return None
    if not isinstance(pattern, str):
        return f"{type(pattern).__name__} isn't a file name or a glob"
    if not pattern:
        return "an empty pattern"
    if "\\" in pattern:
        return f"`{pattern}` has a backslash; patterns use `/` on every platform"
    for part in pattern.split("/"):
        if "**" in part and part != "**":
            return f"`{pattern}` has `**` inside a name; `**` has to be a whole path component, as in `rtl/**/*.sv`"
    return None


def expand(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    allow_empty: bool = False,
) -> list[Path]:
    """The files `patterns` name, as absolute normalised paths, relative patterns starting at `base`.

    The files of each pattern come in turn, each pattern's own in code-point order of their paths, and each
    file is listed once, where it first appears. A wildcard doesn't match a name that starts with `.` unless
    the pattern's component does, and `**` doesn't enter such a directory or `zest-out`. Only files are
    listed. A link to a file is listed under its own path, and `**` follows links to directories without
    going around a loop.

    Raises:
        EvaluationError: a name that doesn't exist, is a directory or is a dangling link, or a glob that
            matches nothing and isn't allowed to (`allow_empty`). The message says which pattern.
    """
    found: dict[str, None] = {}
    listed: dict[str, list[str] | None] = {}
    for pattern in patterns:
        if is_glob(pattern):
            assert isinstance(pattern, str), "only a str is a glob"
            matches = sorted(_glob(pattern, base))
            if not matches and not allow_empty:
                raise EvaluationError(
                    f"`{pattern}` matches no file. If that's expected, write `source(..., allow_empty=True)`"
                )
        else:
            matches = [_literal(pattern, base, listed)]
        for match in matches:
            found.setdefault(match, None)
    return [Path(p) for p in found]


def covers(patterns: Sequence[str | os.PathLike[str]], base: str, path: str, directory: bool = False) -> bool:
    """Whether `patterns` could list `path`, an absolute normalised path, or a file inside it.

    With `directory`, `path` is a directory that is written whole: a pattern that ends at the directory itself
    doesn't cover it, because patterns list files, so only a pattern that goes on below it does.

    This looks at names only and reads no directory. Wildcards and `**` follow the same rules as `expand`.
    """
    target = [p for p in path.split(os.sep) if p]
    for pattern in patterns:
        text = os.fspath(pattern)
        parts = [p for p in os.path.normpath(os.path.join(base, text)).split(os.sep) if p]
        if _covers(parts, target, is_glob(pattern), directory):
            return True
    return False


def _covers(pattern: list[str], path: list[str], glob: bool, directory: bool) -> bool:
    if not path:
        return bool(pattern) or not directory
    if not pattern:
        return False
    head, rest = pattern[0], pattern[1:]
    if glob and head == "**":
        if _covers(rest, path, glob, directory):
            return True
        name = path[0]
        if name.startswith(".") or name in SKIPPED_DIRECTORIES:
            return False
        return _covers(pattern, path[1:], glob, directory)
    if glob and any(c in head for c in WILDCARDS):
        if path[0].startswith(".") and not head.startswith("."):
            return False
        matched = _regex(head).fullmatch(path[0]) is not None
    else:
        matched = head == path[0]
    return matched and _covers(rest, path[1:], glob, directory)


def _literal(pattern: str | os.PathLike[str], base: str, listed: dict[str, list[str] | None]) -> str:
    text = os.fspath(pattern)
    absolute = os.path.normpath(os.path.join(base, text))
    try:
        current = os.path.commonpath([absolute, base])
    except ValueError:  # another drive
        current = os.path.splitdrive(absolute)[0] + os.sep
    relative = os.path.relpath(absolute, current)
    for part in [] if relative == os.curdir else relative.split(os.sep):
        if current not in listed:
            listed[current] = _names(current)
        names = listed[current]
        if names is None:  # a directory that can't be listed: the name can't be checked for its case
            if not os.path.lexists(os.path.join(current, part)):
                raise EvaluationError(_missing(pattern, text, current, part, []))
        elif part not in names:
            raise EvaluationError(_missing(pattern, text, current, part, names))
        current = os.path.join(current, part)
    if os.path.isdir(current):
        raise EvaluationError(f"`{text}` is a directory; a static source lists files. Name its files with a glob")
    if os.path.islink(current) and not os.path.exists(current):
        raise EvaluationError(f"`{text}` is a link to something that doesn't exist")
    if not os.path.isfile(current):
        raise EvaluationError(f"`{text}` isn't a regular file")
    return current


def _missing(pattern: object, text: str, directory: str, part: str, names: list[str]) -> str:
    import difflib

    message = f"`{text}` doesn't exist: no `{part}` in {directory}"
    close = difflib.get_close_matches(part, names, n=1, cutoff=0.6)
    if close:
        message += f". Did you mean `{close[0]}`?"
    if not isinstance(pattern, str) and any(c in text for c in WILDCARDS):
        message += ". Path arguments are literal; pass a str to use wildcards"
    return message


def _names(directory: str) -> list[str] | None:
    """The names in a directory, or None when it can't be listed."""
    try:
        with os.scandir(directory) as entries:
            return [e.name for e in entries]
    except OSError:
        return None


def _regex(component: str) -> re.Pattern[str]:
    out = []
    for c in component:
        out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
    return re.compile("".join(out), re.DOTALL)


def _glob(pattern: str, base: str) -> list[str]:
    parts = pattern.split("/")
    start = os.path.abspath(os.sep) if parts[0] == "" else base
    parts = [p for p in parts if p not in ("", ".")]
    return [os.path.normpath(p) for p in _walk(os.path.abspath(start), parts, [])]


def _id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _entries(directory: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def _walk(directory: str, parts: list[str], above: list[tuple[int, int]]) -> Iterator[str]:
    """The files under `directory` that the components `parts` match. `above` identifies the directories the
    walk is inside, to stop at a link that leads back into one of them."""
    if not parts:
        return
    head, rest = parts[0], parts[1:]
    if head == "..":
        yield from _walk(os.path.dirname(directory), rest, above)
        return
    if head == "**":
        yield from _walk(directory, rest, above) if rest else ()
        here = _id(directory)
        if here is None or here in above:
            return
        for entry in _entries(directory):
            if entry.name.startswith("."):
                continue
            if _is_dir(entry):
                if entry.name in SKIPPED_DIRECTORIES:
                    continue
                yield from _walk(entry.path, parts, [*above, here])
            elif not rest and _is_file(entry):
                yield entry.path
        return
    wild = any(c in head for c in WILDCARDS)
    matcher = _regex(head) if wild else None
    for entry in _entries(directory):
        if matcher is not None:
            if not matcher.fullmatch(entry.name) or (entry.name.startswith(".") and not head.startswith(".")):
                continue
        elif entry.name != head:
            continue
        if rest:
            if _is_dir(entry):
                yield from _walk(entry.path, rest, above)
        elif _is_file(entry):
            yield entry.path


def _is_dir(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir()
    except OSError:
        return False


def _is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file()
    except OSError:
        return False
