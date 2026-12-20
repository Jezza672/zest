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

from zest.state import atomic
from zest.state.layout import Layout

FORMAT = 2


class Node(NamedTuple):
    """The digests and references of one function or class.

    `body` is the digest of its body (for a class, of the whole class) and `full` the digest of the whole definition.
    `refs` are the names the whole definition refers to, `fstrings` the lines of f-strings it passes to `sh`
    and `body_refs` the names its body refers to.
    """

    body: bytes
    full: bytes
    refs: tuple[str, ...]
    fstrings: tuple[int, ...]
    body_refs: tuple[str, ...] = ()


class Analysis(NamedTuple):
    """The result of reading one file: where each top-level function and class starts, and every node by line.

    `top` maps the name of each function and class defined at the top level to the first line of its definition.
    `nodes` maps the first line of the definition of every function and class (a decorator's line, when it has
    decorators) to its `Node`.
    """

    top: dict[str, int]
    nodes: dict[int, Node]


class CodeInfo(NamedTuple):
    """The code digest of a task and the places where it passes f-strings with values to `sh`.

    `fstrings` lists the places as (file, line) pairs, found in the task's closure.
    """

    digest: bytes
    fstrings: tuple[tuple[str, int], ...]


def _strip_docstrings(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr):
                value = body[0].value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    node.body = body[1:] or [ast.Pass()]


def _digest(*nodes: ast.AST) -> bytes:
    h = hashlib.sha256()
    for node in nodes:
        h.update(ast.dump(node, include_attributes=False).encode())
        h.update(b"\0")
    return h.digest()


def _first_line(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


def _names(*nodes: ast.AST) -> tuple[str, ...]:
    return tuple(sorted({n.id for node in nodes for n in ast.walk(node) if isinstance(n, ast.Name)}))


def _fstrings(node: ast.AST) -> tuple[int, ...]:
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
    """The pass over a file's source.

    Raises:
        SyntaxError: the source doesn't parse.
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
    try:
        raw = json.loads(data)
        if raw["format"] != FORMAT:
            return None
        nodes = {
            int(n): Node(bytes.fromhex(b), bytes.fromhex(f), tuple(r), tuple(s), tuple(br))
            for n, (b, f, r, s, br) in raw["nodes"].items()
        }
        return Analysis({k: int(v) for k, v in raw["top"].items()}, nodes)
    except ValueError, KeyError, TypeError:
        return None


def analysis_of(layout: Layout | None, source: bytes) -> Analysis:
    """The pass over `source`, from the memo in `.zest/code/digests/` when it holds one for this source."""
    name = hashlib.sha256(source).hexdigest()
    path = os.path.join(layout.code, "digests", f"{name}.json") if layout is not None else None
    if path is not None:
        try:
            with open(path, "rb") as f:
                found = _load(f.read())
            if found is not None:
                return found
        except OSError:
            pass
    analysis = analyse(source)
    if path is not None:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            atomic.write_atomic(path, _dump(analysis))
        except OSError:
            pass
    return analysis


_distributions: dict[str, list[str]] | None = None


def _distribution_tag(module: str, source: bytes) -> bytes:
    """Identifies the plugin a task comes from.

    That is the name and version of the distribution that installed its module, or the digest of the module's file
    when it isn't installed.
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
    """Returns the bytes that stand for a code object when its source can't be read.

    They are its instructions, names and constants, nested code objects included, without the docstring.
    """
    consts = code.co_consts[1:] if code.co_flags & _HAS_DOCSTRING else code.co_consts
    parts = [code.co_code, repr(code.co_names).encode(), repr(code.co_varnames).encode()]
    parts.extend(_const_bytes(c) for c in consts)
    return b"\0".join(parts)


def _const_bytes(const: object) -> bytes:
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
    """The code digest of the task function `fn`, and the f-strings its closure passes to `sh`.

    `zestfile` and `zestfile_source` say which file holds the source the Zestfile ran, which is read from
    there instead of from the disk. `extra` names functions of the same file that the task refers to besides
    through its body, such as its `@parameter` functions and its fingerprint function. `plugin` is True for a
    task that no Zestfile owns: its digest then covers the distribution it comes from too.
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
