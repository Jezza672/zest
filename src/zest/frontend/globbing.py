"""The files a static source names (wiki Architecture §2, docs/Zestfiles.md `# Sources`).

A pattern is a `str` or a `Path`. A `Path` is always one file name. A `str` without `*` or `?` is a file
name too; otherwise it is a glob, whose wildcards are `*` (any characters in one name), `?` (one character)
and `**` (any number of directories). Names are compared exactly, in every part of a pattern, on every
platform, and patterns use `/` only. Zest reads the directories itself, so what is listed doesn't depend on
the platform's own matching rules.
"""

import difflib
import functools
import os
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path

WILDCARDS = "*?"
DEFAULT_OUTPUT_DIR = "zest-out"
SKIPPED_DIRECTORIES = (DEFAULT_OUTPUT_DIR,)  # `**` doesn't enter these or any directory whose name starts with `.`

_FIELDS = re.compile(r"(?:\{[^{}]*\})+")
_LITERAL_STAR = "\0"  # in a location, a `*` that came from the template itself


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


def output_locations(
    directory: str,
    templates: Iterable[str],
    output_dir: str = DEFAULT_OUTPUT_DIR,
    more: Iterable[str] = (),
) -> tuple[str, ...]:
    """The directories `**` doesn't enter, as absolute normalised directory patterns.

    `templates` are the output templates of the Zestfile in `directory`, taken relative to it. Each run of
    `{...}` fields stands for part of one name and becomes a single `*`, so `build/{top}/` gives
    `<directory>/build/*` and a template without a field names one directory. In a location a `*` is a field
    and every other character, `?` included, matches only itself. `output_dir` is the output directory next to the
    Zestfile, and `more` holds locations of the same form that belong to other Zestfiles (for example the ones
    it includes). Names that start with `.` and directories named `zest-out` are skipped whatever this holds.
    """
    found = [os.path.normpath(os.path.join(directory, output_dir))]
    found += (os.path.normpath(os.path.join(directory, _location(t))) for t in templates)
    found += more
    return tuple(dict.fromkeys(found))


def _location(template: str) -> str:
    """`template` as a location: a `*` for each run of fields, and a stand-in for a `*` of its own."""
    literal = template.replace("*", _LITERAL_STAR)
    return _FIELDS.sub("*", literal)


def expand(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    allow_empty: bool = False,
    exclude: Sequence[str | os.PathLike[str]] = (),
    skip: Sequence[str] = (),
) -> list[Path]:
    """The files `patterns` name, as absolute normalised paths, relative patterns starting at `base`.

    The files of each pattern come in turn, each pattern's own in code-point order of their paths, and each
    file is listed once, where it first appears. A wildcard doesn't match a name that starts with `.` unless
    the pattern's component does, and `**` doesn't enter such a directory, `zest-out`, or a directory that
    matches one of the directory patterns in `skip` (see `output_locations`). Only files are listed. A link to
    a file is listed under its own path, and `**` follows links to directories without going around a loop.

    A file that a pattern in `exclude` matches isn't listed. Those patterns follow the same rules as
    `patterns` and start at `base`. One that ends in `/**` leaves out everything below that directory, and
    `**` doesn't enter the directory. An exclude pattern that matches nothing is fine.

    Raises:
        EvaluationError: a name that doesn't exist, is a directory or is a dangling link, or a glob that
            matches nothing and isn't allowed to (`allow_empty`). The message says which pattern.
    """
    skips = _Skips(base, skip, exclude)
    found: dict[str, None] = {}
    listed: dict[str, list[str] | None] = {}
    for pattern in patterns:
        if is_glob(pattern):
            assert isinstance(pattern, str), "only a str is a glob"
            matches = [m for m in sorted(_glob(pattern, base, skips)) if not skips.excludes_file(_split(m))]
            if not matches and not allow_empty:
                unfiltered = exclude and _glob(pattern, base, _Skips(base, skip, ()))
                left_out = " (`exclude` leaves out everything it matches)" if unfiltered else ""
                raise EvaluationError(
                    f"`{pattern}` matches no file{left_out}. If that's expected, write `source(..., allow_empty=True)`"
                )
        else:
            matches = [_literal(pattern, base, listed)]
            matches = [m for m in matches if not skips.excludes_file(_split(m))]
        for match in matches:
            found.setdefault(match, None)
    return [Path(p) for p in found]


def covers(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    path: str,
    directory: bool = False,
    exclude: Sequence[str | os.PathLike[str]] = (),
    skip: Sequence[str] = (),
) -> bool:
    """Whether `patterns` could list `path`, an absolute normalised path, or a file inside it.

    With `directory`, `path` is a directory that is written whole: a pattern that ends at the directory itself
    doesn't cover it, because patterns list files, so only a pattern that goes on below it does.

    `exclude` and `skip` are as in `expand`. A file that an exclude pattern matches, or that lies below a
    `/**` exclude, isn't covered, and neither is a directory at or below a `/**` exclude directory. A
    file-level exclude doesn't clear a directory that is written whole, because the directory can hold other
    files. `**` doesn't go through the directories in `skip`.

    This looks at names only and reads no directory. Wildcards and `**` follow the same rules as `expand`.
    """
    return covering(patterns, base, path, directory, exclude, skip) is not None


def covering(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    path: str,
    directory: bool = False,
    exclude: Sequence[str | os.PathLike[str]] = (),
    skip: Sequence[str] = (),
) -> str | None:
    """The first of `patterns`, as written, that `covers` says covers `path`, or None when none does."""
    return coverage(patterns, base, exclude, skip)(path, directory)


def coverage(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    exclude: Sequence[str | os.PathLike[str]] = (),
    skip: Sequence[str] = (),
) -> Callable[[str, bool], str | None]:
    """Builds the function that says which pattern covers a path, for one static source.

    The function takes a path and `directory` and returns the first pattern that covers the path, or None. It is
    ready to be asked about many paths. See `covering`.
    """
    skips = _Skips(base, skip, exclude)
    rooted = [(os.fspath(p), _split(os.path.normpath(os.path.join(base, os.fspath(p)))), is_glob(p)) for p in patterns]

    def find(path: str, directory: bool = False) -> str | None:
        target = _split(path)
        if skips.excludes_directory(target) if directory else skips.excludes_file(target):
            return None
        for text, parts, glob in rooted:
            if _covers(parts, target, 0, glob, directory, skips):
                return text
        return None

    return find


def _split(path: str) -> list[str]:
    return [p for p in path.split(os.sep) if p]


class _Skips:
    """The directories `**` doesn't enter and the files left out, for one evaluation or one `covers` question."""

    def __init__(self, base: str, locations: Sequence[str], exclude: Sequence[str | os.PathLike[str]]) -> None:
        self.locations = [_split(p) for p in locations]
        self.files: list[tuple[list[str], bool]] = []  # patterns that match a file: components, is a glob
        self.below: list[list[str]] = []  # the directories whose contents an exclude leaves out
        for pattern in exclude:
            parts = _split(os.path.normpath(os.path.join(base, os.fspath(pattern))))
            glob = is_glob(pattern)
            if glob and os.fspath(pattern).rstrip("/").split("/")[-1] == "**":
                self.below.append(parts[:-1] if parts[-1:] == ["**"] else parts)
            else:
                self.files.append((parts, glob))

    def enters(self, parts: list[str]) -> bool:
        """Whether `**` goes into the directory `parts` (its last component is the name `**` reached)."""
        name = parts[-1]
        if name.startswith(".") or name in SKIPPED_DIRECTORIES:
            return False
        if any(_is_location(p, parts) for p in self.locations):
            return False
        return not any(_match(p, parts, True) for p in self.below)

    def excludes_file(self, parts: list[str]) -> bool:
        """Whether `parts` is excluded.

        `parts` is a file or a path that may lead to files. It is excluded when an exclude matches it or it lies below a
        `/**` exclude directory.
        """
        if any(_match(p, parts, g) for p, g in self.files):
            return True
        return any(_match(p, parts[:k], True) for p in self.below for k in range(len(parts)))

    def excludes_directory(self, parts: list[str]) -> bool:
        """Whether the directory `parts` is at or below a `/**` exclude directory."""
        return any(_match(p, parts[:k], True) for p in self.below for k in range(len(parts) + 1))


def _is_location(pattern: list[str], path: list[str]) -> bool:
    """Whether the location `pattern` (see `output_locations`) names the directory `path`."""
    return len(pattern) == len(path) and all(_location_regex(p).fullmatch(n) for p, n in zip(pattern, path))


@functools.cache
def _location_regex(component: str) -> re.Pattern[str]:
    out = ("[^/]*" if c == "*" else re.escape("*" if c == _LITERAL_STAR else c) for c in component)
    return re.compile("".join(out), re.DOTALL)


def _component(head: str, name: str, glob: bool) -> bool:
    """Whether the pattern component `head` matches `name`."""
    if glob and any(c in head for c in WILDCARDS):
        if name.startswith(".") and not head.startswith("."):
            return False
        return _regex(head).fullmatch(name) is not None
    return head == name


def _match(pattern: list[str], path: list[str], glob: bool) -> bool:
    """Whether the components `pattern` match all of `path`."""
    if not pattern:
        return not path
    head = pattern[0]
    if glob and head == "**":
        if _match(pattern[1:], path, glob):
            return True
        if not path or path[0].startswith(".") or path[0] in SKIPPED_DIRECTORIES:
            return False
        return _match(pattern, path[1:], glob)
    return bool(path) and _component(head, path[0], glob) and _match(pattern[1:], path[1:], glob)


def _covers(pattern: list[str], target: list[str], i: int, glob: bool, directory: bool, skips: _Skips) -> bool:
    """Whether `pattern` could list `target[i:]` or a file inside it, `target[:i]` having been matched."""
    if i == len(target):
        return bool(pattern) or not directory
    if not pattern:
        return False
    head, rest = pattern[0], pattern[1:]
    if glob and head == "**":
        if _covers(rest, target, i, glob, directory, skips):
            return True
        return skips.enters(target[: i + 1]) and _covers(pattern, target, i + 1, glob, directory, skips)
    return _component(head, target[i], glob) and _covers(rest, target, i + 1, glob, directory, skips)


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


@functools.cache
def _regex(component: str) -> re.Pattern[str]:
    out = []
    for c in component:
        out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
    return re.compile("".join(out), re.DOTALL)


def _glob(pattern: str, base: str, skips: _Skips) -> list[str]:
    parts = pattern.split("/")
    start = os.path.abspath(os.sep) if parts[0] == "" else base
    parts = [p for p in parts if p not in ("", ".")]
    return [os.path.normpath(p) for p in _walk(os.path.abspath(start), parts, [], skips)]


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


def _walk(directory: str, parts: list[str], above: list[tuple[int, int]], skips: _Skips) -> Iterator[str]:
    """The files under `directory` that the components `parts` match.

    `above` identifies the directories the walk is inside, to stop at a link that leads back into one of them.
    """
    if not parts:
        return
    head, rest = parts[0], parts[1:]
    if head == "..":
        yield from _walk(os.path.dirname(directory), rest, above, skips)
        return
    if head == "**":
        yield from _walk(directory, rest, above, skips) if rest else ()
        here = _id(directory)
        if here is None or here in above:
            return
        for entry in _entries(directory):
            if entry.name.startswith("."):
                continue
            if _is_dir(entry):
                if not skips.enters(_split(entry.path)):
                    continue
                yield from _walk(entry.path, parts, [*above, here], skips)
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
                yield from _walk(entry.path, rest, above, skips)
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
