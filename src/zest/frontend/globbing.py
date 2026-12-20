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

from zest.core.errors import UsageError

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
    """Say whether a pattern is a glob.

    Args:
        pattern: A pattern given to `source(...)`.

    Returns:
        True for a `str` that has a wildcard; False for a plain name and for any `PathLike`.
    """
    return isinstance(pattern, str) and any(c in pattern for c in WILDCARDS)


def shape_error(pattern: object) -> str | None:
    """Check that a pattern is a valid argument of `source(...)`.

    Args:
        pattern: The argument.

    Returns:
        Why it isn't valid; None when it is.
    """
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
    """List the directories `**` doesn't enter, as absolute normalised directory patterns.

    `templates` are the output templates of the Zestfile in `directory`, taken relative to it. Each run of
    `{...}` fields stands for part of one name and becomes a single `*`, so `build/{top}/` gives
    `<directory>/build/*` and a template without a field names one directory. In a location a `*` is a field
    and every other character, `?` included, matches only itself.

    Names that start with `.` and directories named `zest-out` are skipped whatever this holds.

    Args:
        directory: The directory of the Zestfile.
        templates: The output templates of its tasks.
        output_dir: The output directory next to the Zestfile.
        more: Locations of the same form that belong to other Zestfiles, for example the ones it includes.

    Returns:
        The locations, each once.
    """
    found = [os.path.normpath(os.path.join(directory, output_dir))]
    found += (os.path.normpath(os.path.join(directory, _location(t))) for t in templates)
    found += more
    return tuple(dict.fromkeys(found))


def _location(template: str) -> str:
    """Turn an output template into a location.

    Args:
        template: The output template.

    Returns:
        The template with a `*` for each run of fields, and a stand-in for a `*` of its own.
    """
    literal = template.replace("*", _LITERAL_STAR)
    return _FIELDS.sub("*", literal)


def expand(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    allow_empty: bool = False,
    exclude: Sequence[str | os.PathLike[str]] = (),
    skip: Sequence[str] = (),
) -> list[Path]:
    """List the files that patterns name.

    The files of each pattern come in turn, each pattern's own in code-point order of their paths, and each
    file is listed once, where it first appears. A wildcard doesn't match a name that starts with `.` unless
    the pattern's component does, and `**` doesn't enter such a directory, `zest-out`, or a directory that
    matches one of the directory patterns in `skip` (see `output_locations`). Only files are listed. A link to
    a file is listed under its own path, and `**` follows links to directories without going around a loop.

    A file that a pattern in `exclude` matches isn't listed. Those patterns follow the same rules as
    `patterns` and start at `base`. One that ends in `/**` leaves out everything below that directory, and
    `**` doesn't enter the directory. An exclude pattern that matches nothing is fine.

    Args:
        patterns: File names and globs. Relative ones start at `base`.
        base: The directory relative patterns start at.
        allow_empty: Accept a glob that matches nothing.
        exclude: Names and globs whose files are left out.
        skip: Directory patterns that `**` doesn't enter.

    Returns:
        The files, as absolute normalised paths.

    Raises:
        EvaluationError: A name that doesn't exist, is a directory or is a dangling link, or a glob that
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


def files_matching(patterns: Sequence[str], base: str) -> list[str]:
    """List the files that `@modifies` patterns match now.

    A glob that matches nothing, a file name that doesn't exist yet and a link at a file name whose target
    doesn't exist add no file and are no error: the files a task edits can be missing before it runs, and
    writing through a dangling link creates the file.

    Args:
        patterns: The patterns, as given to `@modifies`. Relative ones start at `base`.
        base: The directory relative patterns start at.

    Returns:
        The absolute normalised paths, each once, sorted.

    Raises:
        UsageError: A file name that exists but isn't a regular file, such as a directory, a pipe or a socket.
    """
    found: set[str] = set()
    for pattern in patterns:
        if not is_glob(pattern):
            path = os.path.join(base, pattern)
            if not os.path.lexists(path) or (os.path.islink(path) and not os.path.exists(path)):
                continue
            if not os.path.isdir(path) and not os.path.isfile(path):
                raise UsageError(
                    f"`@modifies` names `{pattern}`, which isn't a regular file\n"
                    "name a regular file, or a glob that matches regular files"
                )
        try:
            found.update(str(p) for p in expand([pattern], base, allow_empty=True))
        except EvaluationError as e:
            raise UsageError(f"`@modifies` can't list `{pattern}`: {e}\nfix the `@modifies` pattern") from e
    return sorted(found)


def directory_error(pattern: str, base: str) -> str | None:
    """Check that a `@modifies` file name isn't a directory.

    Args:
        pattern: A pattern given to `@modifies`.
        base: The directory a relative pattern starts at.

    Returns:
        A message for a file name that is an existing directory; None for a glob and for anything else.
    """
    if is_glob(pattern) or not os.path.isdir(os.path.join(base, pattern)):
        return None
    return f"`{pattern}` is a directory; `@modifies` lists files. Name its files with a glob, such as `{pattern}/**`"


def covers(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    path: str,
    directory: bool = False,
    exclude: Sequence[str | os.PathLike[str]] = (),
    skip: Sequence[str] = (),
) -> bool:
    """Say whether patterns could list a path, or a file inside it.

    With `directory`, `path` is a directory that is written whole: a pattern that ends at the directory itself
    doesn't cover it, because patterns list files, so only a pattern that goes on below it does.

    `exclude` and `skip` are as in `expand`. A file that an exclude pattern matches, or that lies below a
    `/**` exclude, isn't covered, and neither is a directory at or below a `/**` exclude directory. A
    file-level exclude doesn't clear a directory that is written whole, because the directory can hold other
    files. `**` doesn't go through the directories in `skip`.

    This looks at names only and reads no directory. Wildcards and `**` follow the same rules as `expand`.

    Args:
        patterns: The source's file names and globs.
        base: The directory relative patterns start at.
        path: An absolute normalised path.
        directory: Whether `path` is a directory that is written whole.
        exclude: Names and globs whose files are left out.
        skip: Directory patterns that `**` doesn't enter.

    Returns:
        True when some pattern could list `path` or a file inside it.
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
    """Find the pattern that covers a path.

    Args:
        patterns: The source's file names and globs.
        base: The directory relative patterns start at.
        path: An absolute normalised path.
        directory: Whether `path` is a directory that is written whole.
        exclude: Names and globs whose files are left out.
        skip: Directory patterns that `**` doesn't enter.

    Returns:
        The first of `patterns`, as written, that `covers` says covers `path`; None when none does.
    """
    return coverage(patterns, base, exclude, skip)(path, directory)


def coverage(
    patterns: Sequence[str | os.PathLike[str]],
    base: str,
    exclude: Sequence[str | os.PathLike[str]] = (),
    skip: Sequence[str] = (),
) -> Callable[[str, bool], str | None]:
    """Build the function that says which pattern covers a path, for one static source.

    The function takes a path and `directory` and returns the first pattern that covers the path, or None. It is
    ready to be asked about many paths. See `covering`.

    Args:
        patterns: The source's file names and globs.
        base: The directory relative patterns start at.
        exclude: Names and globs whose files are left out.
        skip: Directory patterns that `**` doesn't enter.

    Returns:
        The function.
    """
    skips = _Skips(base, skip, exclude)
    rooted = [(os.fspath(p), _split(os.path.normpath(os.path.join(base, os.fspath(p)))), is_glob(p)) for p in patterns]

    def find(path: str, directory: bool = False) -> str | None:
        """Find the pattern that covers a path.

        Args:
            path: An absolute normalised path.
            directory: Whether `path` is a directory that is written whole.

        Returns:
            The first pattern, as written, that covers the path; None when none does or an exclude leaves it out.
        """
        target = _split(path)
        if skips.excludes_directory(target) if directory else skips.excludes_file(target):
            return None
        for text, parts, glob in rooted:
            if _covers(parts, target, 0, glob, directory, skips):
                return text
        return None

    return find


def _split(path: str) -> list[str]:
    """Split a path into its components.

    Args:
        path: The path.

    Returns:
        The non-empty components.
    """
    return [p for p in path.split(os.sep) if p]


class _Skips:
    """The directories `**` doesn't enter and the files left out, for one evaluation or one `covers` question."""

    def __init__(self, base: str, locations: Sequence[str], exclude: Sequence[str | os.PathLike[str]]) -> None:
        """Prepare the rules for one evaluation.

        Args:
            base: The directory relative exclude patterns start at.
            locations: Directory patterns that `**` doesn't enter (see `output_locations`).
            exclude: The exclude patterns.
        """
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
        """Say whether `**` goes into a directory.

        Args:
            parts: The directory's components; the last is the name `**` reached.

        Returns:
            False for a name that starts with `.`, a skipped name, an output location or a directory below a
            `/**` exclude.
        """
        name = parts[-1]
        if name.startswith(".") or name in SKIPPED_DIRECTORIES:
            return False
        if any(_is_location(p, parts) for p in self.locations):
            return False
        return not any(_match(p, parts, True) for p in self.below)

    def excludes_file(self, parts: list[str]) -> bool:
        """Say whether a path is excluded.

        `parts` is a file or a path that may lead to files. It is excluded when an exclude matches it or it lies below a
        `/**` exclude directory.

        Args:
            parts: The path's components.

        Returns:
            True when it is excluded.
        """
        if any(_match(p, parts, g) for p, g in self.files):
            return True
        return any(_match(p, parts[:k], True) for p in self.below for k in range(len(parts)))

    def excludes_directory(self, parts: list[str]) -> bool:
        """Say whether a directory is at or below a `/**` exclude directory.

        Args:
            parts: The directory's components.

        Returns:
            True when it is.
        """
        return any(_match(p, parts[:k], True) for p in self.below for k in range(len(parts) + 1))


def _is_location(pattern: list[str], path: list[str]) -> bool:
    """Say whether an output location names a directory.

    Args:
        pattern: The location's components (see `output_locations`).
        path: The directory's components.

    Returns:
        True when both have the same number of components and each matches.
    """
    return len(pattern) == len(path) and all(_location_regex(p).fullmatch(n) for p, n in zip(pattern, path))


@functools.cache
def _location_regex(component: str) -> re.Pattern[str]:
    """Make the regular expression for one component of an output location.

    Args:
        component: A component of a location, where `*` stands for a field.

    Returns:
        The expression, in which `*` matches any run of characters except `/` and every other character matches
        only itself.
    """
    out = ("[^/]*" if c == "*" else re.escape("*" if c == _LITERAL_STAR else c) for c in component)
    return re.compile("".join(out), re.DOTALL)


def _component(head: str, name: str, glob: bool) -> bool:
    """Say whether a pattern component matches a name.

    Args:
        head: The pattern component.
        name: The name in the path.
        glob: Whether the pattern is a glob, so that wildcards count.

    Returns:
        True when they match. A wildcard doesn't match a name that starts with `.` unless the component does.
    """
    if glob and any(c in head for c in WILDCARDS):
        if name.startswith(".") and not head.startswith("."):
            return False
        return _regex(head).fullmatch(name) is not None
    return head == name


def _match(pattern: list[str], path: list[str], glob: bool) -> bool:
    """Say whether the components of a pattern match all of a path.

    Args:
        pattern: The pattern's components.
        path: The path's components.
        glob: Whether the pattern is a glob.

    Returns:
        True when they match. A `**` component doesn't go through a name that starts with `.` or is in
        `SKIPPED_DIRECTORIES`.
    """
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
    """Say whether a pattern could list a target or a file inside it.

    Args:
        pattern: The pattern's components still to match.
        target: The path's components.
        i: How many components of `target` have been matched.
        glob: Whether the pattern is a glob.
        directory: Whether the target is a directory that is written whole.
        skips: The directories `**` doesn't enter.

    Returns:
        True when the rest of the pattern could cover `target[i:]`.
    """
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
    """Check a file name that isn't a glob and find the file.

    The path is checked one component at a time against the names the directory holds, so that a name with the
    wrong case is reported.

    Args:
        pattern: The name as given.
        base: The directory a relative name starts at.
        listed: The names each directory holds, which this fills in; None for a directory that can't be listed.

    Returns:
        The file's absolute normalised path.

    Raises:
        EvaluationError: The name doesn't exist, is a directory, is a dangling link or isn't a regular file.
    """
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
    """Word the error for a name that doesn't exist.

    Args:
        pattern: The name as given.
        text: The name as text.
        directory: The directory in which a component is missing.
        part: The missing component.
        names: The names the directory holds, which a close match is taken from.

    Returns:
        The message, with a suggestion when a name is close.
    """
    message = f"`{text}` doesn't exist: no `{part}` in {directory}"
    close = difflib.get_close_matches(part, names, n=1, cutoff=0.6)
    if close:
        message += f". Did you mean `{close[0]}`?"
    if not isinstance(pattern, str) and any(c in text for c in WILDCARDS):
        message += ". Path arguments are literal; pass a str to use wildcards"
    return message


def _names(directory: str) -> list[str] | None:
    """List the names in a directory.

    Args:
        directory: The directory.

    Returns:
        The names; None when the directory can't be listed.
    """
    try:
        with os.scandir(directory) as entries:
            return [e.name for e in entries]
    except OSError:
        return None


@functools.cache
def _regex(component: str) -> re.Pattern[str]:
    """Make the regular expression for one glob component.

    Args:
        component: A component of a glob.

    Returns:
        The expression, in which `*` matches any run of characters except `/` and `?` any one character.
    """
    out = []
    for c in component:
        out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
    return re.compile("".join(out), re.DOTALL)


def _glob(pattern: str, base: str, skips: _Skips) -> list[str]:
    """List the files that a glob matches.

    Args:
        pattern: The glob, using `/` separators.
        base: The directory a relative glob starts at.
        skips: The directories `**` doesn't enter and the files left out.

    Returns:
        The files, as absolute normalised paths, in no fixed order.
    """
    parts = pattern.split("/")
    start = os.path.abspath(os.sep) if parts[0] == "" else base
    parts = [p for p in parts if p not in ("", ".")]
    return [os.path.normpath(p) for p in _walk(os.path.abspath(start), parts, [], skips)]


def _id(path: str) -> tuple[int, int] | None:
    """Identify a file or directory by its device and inode.

    Args:
        path: The path.

    Returns:
        The pair; None when the path can't be read.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _entries(directory: str) -> list[os.DirEntry[str]]:
    """List the entries of a directory.

    Args:
        directory: The directory.

    Returns:
        The entries sorted by name; empty when the directory can't be read.
    """
    try:
        with os.scandir(directory) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def _walk(directory: str, parts: list[str], above: list[tuple[int, int]], skips: _Skips) -> Iterator[str]:
    """Find the files under a directory that some pattern components match.

    Args:
        directory: The directory to search.
        parts: The pattern components still to match.
        above: The identities of the directories the walk is inside, to stop at a link that leads back into one of
            them.
        skips: The directories `**` doesn't enter and the files left out.

    Yields:
        The path of each matching file.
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
    """Say whether an entry is a directory, following links.

    Args:
        entry: The directory entry.

    Returns:
        True for a directory, or a link to one; False when that can't be told.
    """
    try:
        return entry.is_dir()
    except OSError:
        return False


def _is_file(entry: os.DirEntry[str]) -> bool:
    """Say whether an entry is a file, following links.

    Args:
        entry: The directory entry.

    Returns:
        True for a file, or a link to one; False when that can't be told.
    """
    try:
        return entry.is_file()
    except OSError:
        return False
