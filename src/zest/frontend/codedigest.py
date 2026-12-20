"""The code digest of a task (wiki Architecture §2, §5, J22).

One pass over a Zestfile's syntax tree finds, for each function and class, a digest of its body without
comments, docstrings, formatting or positions, the names it refers to, and the f-strings with values that it
passes directly to `sh`. A task's digest covers its body and the digests of the functions and classes of the
same file that it refers to, followed transitively. Its `@parameter` functions and its fingerprint function
count as functions it refers to. Decorators and the signature of the task itself aren't part of it, because
what they declare reaches the key in other ways.

The result of the pass is memoised in `.zest/code/digests/` by the digest of the file's source.
"""

import ast
import hashlib
import json
import os
import types
from collections.abc import Sequence
from typing import NamedTuple

from zest.state import atomic, records
from zest.state.layout import Layout

FORMAT = 2


class Node(NamedTuple):
    """The digests and references of one function or class."""

    body: bytes
    """The digest of its body; for a class, of the whole class."""
    full: bytes
    """The digest of the whole definition."""
    refs: tuple[str, ...]
    """The names the whole definition refers to."""
    fstrings: tuple[int, ...]
    """The lines of the f-strings with values that it passes to `sh`."""
    body_refs: tuple[str, ...] = ()
    """The names its body refers to."""


class Analysis(NamedTuple):
    """The result of reading one file: where each top-level function and class starts, and every node by line."""

    top: dict[str, int]
    """The first line of the definition of each function and class defined at the top level, by name."""
    nodes: dict[int, Node]
    """The `Node` of every function and class, by the first line of its definition.

    The first line is a decorator's line when the definition has decorators.
    """


class CodeInfo(NamedTuple):
    """The code digest of a task and the places where it passes f-strings with values to `sh`."""

    digest: bytes
    """The digest of the task's code and of everything in the same file that it refers to."""
    fstrings: tuple[tuple[str, int], ...]
    """The (file, line) of each f-string with values passed to `sh`, found in the task's closure."""


def _strip_docstrings(tree: ast.AST) -> None:
    """Remove the docstrings from a syntax tree, so that editing one doesn't change a digest.

    Args:
        tree: The tree, which is changed in place.
    """
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr):
                value = body[0].value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    node.body = body[1:] or [ast.Pass()]


def _digest(*nodes: ast.AST) -> bytes:
    """Hash syntax-tree nodes, ignoring their positions.

    Args:
        *nodes: The nodes.

    Returns:
        The SHA-256 digest of the nodes' dumps.
    """
    h = hashlib.sha256()
    for node in nodes:
        h.update(ast.dump(node, include_attributes=False).encode())
        h.update(b"\0")
    return h.digest()


def _first_line(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    """Find the first line of a definition, counting its decorators.

    Args:
        node: The function or class definition.

    Returns:
        The smallest line number among the definition and its decorators.
    """
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


def _names(*nodes: ast.AST) -> tuple[str, ...]:
    """Collect the names that nodes refer to.

    Args:
        *nodes: The nodes to search, subtrees included.

    Returns:
        The distinct names, sorted.
    """
    return tuple(sorted({n.id for node in nodes for n in ast.walk(node) if isinstance(n, ast.Name)}))


def _fstrings(node: ast.AST) -> tuple[int, ...]:
    """Find the f-strings with values that a node passes directly to `sh`.

    Args:
        node: The node to search, subtrees included.

    Returns:
        The line of each such f-string, sorted.
    """
    found = set()
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if not (
            isinstance(func, ast.Name) and func.id == "sh" or isinstance(func, ast.Attribute) and func.attr == "sh"
        ):
            continue
        for arg in call.args[:1]:
            if isinstance(arg, ast.JoinedStr) and any(isinstance(v, ast.FormattedValue) for v in arg.values):
                found.add(arg.lineno)
    return tuple(sorted(found))


def analyse(source: bytes | str) -> Analysis:
    """Read the digests and references of every function and class in a file.

    Args:
        source: The file's source.

    Returns:
        The top-level names and the node of each definition.

    Raises:
        SyntaxError: The source doesn't parse.
    """
    tree = ast.parse(source)
    _strip_docstrings(tree)
    top: dict[str, int] = {}
    nodes: dict[int, Node] = {}
    for stmt in ast.walk(tree):
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        line = _first_line(stmt)
        if isinstance(stmt, ast.ClassDef):
            body, body_refs = _digest(stmt), _names(stmt)
        else:
            body, body_refs = _digest(*stmt.body), _names(*stmt.body)
        nodes.setdefault(line, Node(body, _digest(stmt), _names(stmt), _fstrings(stmt), body_refs))
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            top.setdefault(stmt.name, _first_line(stmt))
    return Analysis(top, nodes)


def _dump(analysis: Analysis) -> bytes:
    """Serialise an analysis for the memo.

    Args:
        analysis: The analysis.

    Returns:
        JSON bytes that `_load` reads.
    """
    raw = {
        "format": FORMAT,
        "top": analysis.top,
        "nodes": {
            str(n): [v.body.hex(), v.full.hex(), list(v.refs), list(v.fstrings), list(v.body_refs)]
            for n, v in analysis.nodes.items()
        },
    }
    return json.dumps(raw).encode()


def _load(data: bytes) -> Analysis | None:
    """Read an analysis from the memo.

    Args:
        data: The bytes `_dump` wrote.

    Returns:
        The analysis; None when the data isn't valid JSON or has another format version.
    """
    raw = records.parse_json(data, FORMAT)
    if raw is None:
        return None
    nodes = {
        int(n): Node(bytes.fromhex(b), bytes.fromhex(f), tuple(r), tuple(s), tuple(br))
        for n, (b, f, r, s, br) in raw["nodes"].items()
    }
    return Analysis({k: int(v) for k, v in raw["top"].items()}, nodes)


def analysis_of(layout: Layout | None, source: bytes) -> Analysis:
    """Find the analysis of a source, from the memo in `.zest/code/digests/` when it holds one for this source.

    The analysis is memoised after it is made. A memo that can't be read or written is ignored.

    Args:
        layout: The project's `.zest/`; None to skip the memo.
        source: The file's source.

    Returns:
        The analysis.

    Raises:
        SyntaxError: The source doesn't parse.
    """
    name = hashlib.sha256(source).hexdigest()
    path = os.path.join(layout.code, "digests", f"{name}.json") if layout is not None else None
    if path is not None:
        try:
            f = records.open_record(path)
            found = None
            if f is not None:
                with f:
                    found = _load(f.read())
        except OSError:
            found = None  # an unreadable memo costs only the pass it saves
        if found is not None:
            return found
    analysis = analyse(source)
    if path is not None:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            atomic.write_atomic(path, _dump(analysis))
        except OSError:
            # The memo only saves time on the next invocation, so a directory that can't be written (read-only
            # checkout, full disk) costs nothing but that.
            pass
    return analysis


_distributions: dict[str, list[str]] | None = None


def _distribution_tag(module: str, source: bytes) -> bytes:
    """Identify the plugin a task comes from.

    That is the name and version of the distribution that installed its module, or the digest of the module's file
    when it isn't installed.

    Args:
        module: The task's module name.
        source: The module's source, used when no distribution installed it.

    Returns:
        The tag, which goes into the code digest.
    """
    global _distributions
    # importlib.metadata takes about 30 ms to import, and only a task that calls a plugin needs it.
    from importlib import metadata

    if _distributions is None:
        _distributions = {k: list(v) for k, v in metadata.packages_distributions().items()}
    names = _distributions.get(module.partition(".")[0])
    if names:
        try:
            return f"dist:{names[0]}=={metadata.version(names[0])}".encode()
        except metadata.PackageNotFoundError:
            pass
    return b"file:" + hashlib.sha256(source).digest()


_HAS_DOCSTRING = 0x4000000  # `co_flags` bit: the first constant is the docstring


def _code_bytes(code: types.CodeType) -> bytes:
    """Build the bytes that stand for a code object when its source can't be read.

    They are its instructions, names and constants, nested code objects included, without the docstring.

    Args:
        code: The code object.

    Returns:
        The bytes.
    """
    consts = code.co_consts[1:] if code.co_flags & _HAS_DOCSTRING else code.co_consts
    parts = [code.co_code, repr(code.co_names).encode(), repr(code.co_varnames).encode()]
    parts.extend(_const_bytes(c) for c in consts)
    return b"\0".join(parts)


def _const_bytes(const: object) -> bytes:
    """Build the bytes that stand for a constant of a code object.

    Args:
        const: The constant: a code object, a tuple, a frozenset or a plain value.

    Returns:
        The bytes. A code object, tuple or frozenset is represented by its contents, and any other constant by its
        type and `repr`.
    """
    if isinstance(const, types.CodeType):
        return b"code(" + _code_bytes(const) + b")"
    if isinstance(const, tuple):
        return b"(" + b",".join(_const_bytes(c) for c in const) + b")"
    if isinstance(const, frozenset):
        return b"{" + b",".join(sorted(_const_bytes(c) for c in const)) + b"}"
    return type(const).__name__.encode() + b":" + repr(const).encode()


def task_code(
    layout: Layout | None,
    fn: types.FunctionType,
    zestfile: str | None = None,
    zestfile_source: bytes | None = None,
    extra: Sequence[str] = (),
    plugin: bool = False,
) -> CodeInfo:
    """Compute the code digest of a task function.

    `zestfile` and `zestfile_source` say which file holds the source the Zestfile ran, which is read from
    there instead of from the disk. `extra` names functions of the same file that the task refers to besides
    through its body, such as its `@parameter` functions and its fingerprint function.

    Args:
        layout: The project's `.zest/`, for the memo of the analysis; None to go without it.
        fn: The task function.
        zestfile: The path of the Zestfile that owns the task.
        zestfile_source: The source of `zestfile` as it ran.
        extra: Names of functions in the same file that the digest should cover.
        plugin: True for a task that no Zestfile owns: its digest then covers the distribution it comes from too.

    Returns:
        The digest, and the f-strings with values that the task and what it refers to pass to `sh`.
    """
    code = fn.__code__
    path = code.co_filename
    if zestfile is not None and zestfile_source is not None and os.path.abspath(path) == os.path.abspath(zestfile):
        source = zestfile_source
    else:
        try:
            with open(path, "rb") as f:
                source = f.read()
        except OSError:
            source = b""
    try:
        analysis = analysis_of(layout, source)
    except SyntaxError, ValueError:
        analysis = Analysis({}, {})
    entry = analysis.nodes.get(code.co_firstlineno)
    h = hashlib.sha256()
    lines: list[tuple[str, int]] = []
    if entry is None:
        h.update(b"code" + _code_bytes(code))
        refs: list[str] = list(code.co_names)
    else:
        h.update(b"body" + entry.body)
        refs = list(entry.body_refs)
        lines.extend((path, n) for n in entry.fstrings)
    seen: dict[str, Node] = {}
    todo = [*refs, *extra]
    while todo:
        name = todo.pop()
        line = analysis.top.get(name)
        if line is None or name in seen:
            continue
        node = analysis.nodes[line]
        seen[name] = node
        todo.extend(node.refs)
        lines.extend((path, n) for n in node.fstrings)
    for name in sorted(seen):
        h.update(name.encode() + b"\0" + seen[name].full)
    if plugin:
        h.update(_distribution_tag(getattr(fn, "__module__", "") or "", source))
    return CodeInfo(h.digest(), tuple(dict.fromkeys(lines)))
