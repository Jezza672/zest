"""The meta-path finder for `zest.zestfiles.*` (J10), with snapshots and cached bytecode (J5, J48).

A Zestfile is executed as a module named from its path relative to the project root, so a pickled value
whose class a Zestfile defines unpickles in any process whose project is at the same path. The name of
the Zestfile at the project root is `zest.zestfiles.__root__`.
"""

import ast
import contextlib
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import marshal
import os
import re
import sys
from collections.abc import Sequence
from types import CodeType, ModuleType
from typing import ClassVar

from zest.core.errors import UsageError
from zest.frontend import transform

# Bump when frontend/transform.py changes what it produces, so cached bytecode is rebuilt.
TRANSFORM_VERSION = 1

PACKAGE = "zest.zestfiles"
ROOT_NAME = "__root__"
_BYTECODE_HEADER = b"ZESTPYC %d %d %s\n"

_escape_re = re.compile(r"[^A-Za-z0-9_\-]")
_unescape_re = re.compile(r"_x([0-9a-f]{2})_")


class ZestfileSource:
    """The exact source of a Zestfile the importer will execute."""

    __slots__ = ("digest", "path", "source")

    def __init__(self, path: str, source: bytes) -> None:
        self.path = path
        self.source = source
        self.digest = hashlib.sha256(source).hexdigest()


class _State:
    root: str | None = None
    sources: ClassVar[dict[str, ZestfileSource]] = {}
    executed: ClassVar[set[str]] = set()  # module names whose Zestfile has been executed
    finder: Finder | None = None


def _escape(segment: str) -> str:
    if segment == "..":
        return "__up__"
    return _escape_re.sub(lambda m: f"_x{ord(m.group()):02x}_", segment)


def _unescape(segment: str) -> str:
    if segment == "__up__":
        return ".."
    return _unescape_re.sub(lambda m: chr(int(m.group(1), 16)), segment)


def module_name(root: str, zestfile: str) -> str:
    """The module name of the Zestfile at `zestfile`, from its directory relative to `root`."""
    rel = os.path.relpath(os.path.dirname(os.path.abspath(zestfile)), root)
    if rel == ".":
        return f"{PACKAGE}.{ROOT_NAME}"
    return PACKAGE + "." + ".".join(_escape(part) for part in rel.split(os.sep))


def _path_for(root: str, fullname: str) -> tuple[str, str | None]:
    """The directory a module name stands for, and its Zestfile if it has one."""
    rest = fullname[len(PACKAGE) + 1 :]
    if rest == ROOT_NAME:
        directory = root
    else:
        directory = os.path.normpath(os.path.join(root, *(_unescape(p) for p in rest.split("."))))
    zestfile = os.path.join(directory, "Zestfile.py")
    return directory, zestfile if os.path.isfile(zestfile) else None


def install(root: str) -> None:
    """Serve `zest.zestfiles.*` for the project at `root`, forgetting any earlier project's modules."""
    if _State.root is not None and _State.root != root:
        for name in [n for n in sys.modules if n.startswith(PACKAGE + ".")]:
            del sys.modules[name]
        _State.sources.clear()
        _State.executed.clear()
    _State.root = root
    if _State.finder is None:
        _State.finder = Finder()
        sys.meta_path.insert(0, _State.finder)


def _installed_root() -> str:
    """The project root that `install` set.

    Returns:
        The root.

    Raises:
        RuntimeError: `install` hasn't been called.
    """
    if _State.root is None:
        raise RuntimeError("importhook.install() hasn't been called")
    return _State.root


def register(path: str, source: bytes | None = None) -> ZestfileSource:
    """Record the source the importer will execute for the Zestfile at `path`.

    Args:
        path: The Zestfile.
        source: Its source. Read from disk when not given.

    Returns:
        The recorded source.

    Raises:
        RuntimeError: `install` hasn't been called.
    """
    root = _installed_root()
    path = os.path.abspath(path)
    if source is None:
        with open(path, "rb") as f:
            source = f.read()
    found = ZestfileSource(path, source)
    name = module_name(root, path)
    old = _State.sources.get(name)
    if old is not None and old.digest != found.digest:
        sys.modules.pop(name, None)
        _State.executed.discard(name)
    _State.sources[name] = found
    return found


def import_zestfile(path: str) -> ModuleType:
    """Execute the Zestfile (once per source) as its module and return the module.

    Args:
        path: The Zestfile.

    Returns:
        The module.

    Raises:
        RuntimeError: `install` hasn't been called.
    """
    name = module_name(_installed_root(), path)
    if name not in _State.sources:
        register(path)
    if name not in _State.executed:
        # an empty namespace made while importing a descendant stands in for this module until it runs
        sys.modules.pop(name, None)
    return importlib.import_module(name)


class Finder(importlib.abc.MetaPathFinder):
    """Finds `zest.zestfiles.*`. Only a module whose source has been registered runs its Zestfile; the
    packages above it are empty namespaces, so importing `a.b` doesn't run the Zestfile of `a`."""

    def find_spec(
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> importlib.machinery.ModuleSpec | None:
        root = _State.root
        if root is None or not fullname.startswith(PACKAGE + "."):
            return None
        directory, zestfile = _path_for(root, fullname)
        registered = _State.sources.get(fullname)
        if registered is None and zestfile is None and not os.path.isdir(directory):
            return None
        spec = importlib.machinery.ModuleSpec(
            fullname, Loader(registered, zestfile), origin=zestfile or directory, is_package=True
        )
        spec.submodule_search_locations = []
        return spec


class Loader(importlib.abc.Loader):
    def __init__(self, registered: ZestfileSource | None, zestfile: str | None) -> None:
        self.registered = registered
        self.zestfile = zestfile  # the Zestfile in this directory, which runs only once registered

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        found = self.registered
        if found is None:
            return  # an empty namespace: the directory's Zestfile hasn't been asked for
        _State.executed.add(module.__name__)
        module.__file__ = found.path
        code = _compile(found)
        directory = os.path.dirname(found.path)
        if directory not in sys.path:
            sys.path.insert(0, directory)
        before = os.getcwd()
        os.chdir(directory)
        try:
            exec(code, module.__dict__)  # noqa: S102 -- running the Zestfile is the point
        finally:
            os.chdir(before)


def _bytecode_path(key: str) -> str | None:
    """Where the bytecode with this key is kept, creating `.zest/` for it if there isn't one.

    The fast-path commands load Zestfiles too, and compiling each time would cost more than the budget
    allows (J48), so they keep bytecode here. `.zest/` is created by state.layout, which is imported only
    when it has to be made.
    """
    root = _State.root
    if root is None:
        return None
    pyc = os.path.join(root, ".zest", "code", "pyc")
    if not os.path.isdir(pyc):
        try:
            # Kept off the fast path (J45): zest.state.
            from zest.state import layout
            from zest.state.errors import StateError

            try:
                layout.create_root(root)
            except StateError:
                return None
            os.makedirs(pyc, exist_ok=True)
        except OSError:
            return None
    return os.path.join(pyc, f"{key}-{TRANSFORM_VERSION}-{sys.implementation.cache_tag}.pyc")


def _compile(found: ZestfileSource) -> CodeType:
    """The code object for a Zestfile, from cached bytecode when there is some."""
    # The code object records the file name, so the key covers the path as well as the source.
    key = hashlib.sha256(f"{found.path}\0{found.digest}".encode()).hexdigest()
    cache = _bytecode_path(key)
    header = _BYTECODE_HEADER % (TRANSFORM_VERSION, sys.hexversion, key.encode())
    if cache is not None:
        try:
            with open(cache, "rb") as f:
                data = f.read()
            if data.startswith(header):
                return marshal.loads(data[len(header) :])
        except OSError, ValueError, EOFError, TypeError:
            pass

    try:
        tree = ast.parse(found.source, found.path)
    except SyntaxError as e:
        raise UsageError(f"{found.path}:{e.lineno}: syntax error: {e.msg}") from e
    code = compile(transform.transform(tree), found.path, "exec", dont_inherit=True)
    if cache is not None:
        _store_bytecode(cache, header + marshal.dumps(code))
    return code


def _store_bytecode(path: str, data: bytes) -> None:
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
