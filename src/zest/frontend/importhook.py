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
        """Record a Zestfile's source and its digest.

        Args:
            path: The Zestfile's path.
            source: The Zestfile's bytes, as they were read.
        """
        self.path = path
        self.source = source
        self.digest = hashlib.sha256(source).hexdigest()


class _State:
    root: str | None = None
    sources: ClassVar[dict[str, ZestfileSource]] = {}
    executed: ClassVar[set[str]] = set()  # module names whose Zestfile has been executed
    finder: Finder | None = None


def _escape(segment: str) -> str:
    """Make a directory name usable as a module name component.

    Args:
        segment: One component of a directory path.

    Returns:
        `__up__` for `..`; otherwise the segment with each character that a module name can't hold written as
        `_x<hex>_`.
    """
    if segment == "..":
        return "__up__"
    return _escape_re.sub(lambda m: f"_x{ord(m.group()):02x}_", segment)


def _unescape(segment: str) -> str:
    """Undo `_escape`.

    Args:
        segment: A component of a module name.

    Returns:
        The directory name it stands for.
    """
    if segment == "__up__":
        return ".."
    return _unescape_re.sub(lambda m: chr(int(m.group(1), 16)), segment)


def module_name(root: str, zestfile: str) -> str:
    """Name the module of a Zestfile, from its directory relative to the project root.

    Args:
        root: The project root.
        zestfile: The Zestfile's path.

    Returns:
        The module name.
    """
    rel = os.path.relpath(os.path.dirname(os.path.abspath(zestfile)), root)
    if rel == ".":
        return f"{PACKAGE}.{ROOT_NAME}"
    return PACKAGE + "." + ".".join(_escape(part) for part in rel.split(os.sep))


def _path_for(root: str, fullname: str) -> tuple[str, str | None]:
    """Find the directory that a module name stands for.

    Args:
        root: The project root.
        fullname: The module name.

    Returns:
        The directory, and its `Zestfile.py` when it has one; None for the second when it hasn't.
    """
    rest = fullname[len(PACKAGE) + 1 :]
    if rest == ROOT_NAME:
        directory = root
    else:
        directory = os.path.normpath(os.path.join(root, *(_unescape(p) for p in rest.split("."))))
    zestfile = os.path.join(directory, "Zestfile.py")
    return directory, zestfile if os.path.isfile(zestfile) else None


def install(root: str) -> None:
    """Serve `zest.zestfiles.*` for the project at `root`, forgetting any earlier project's modules.

    Args:
        root: The project root.
    """
    if _State.root is not None and _State.root != root:
        for name in [n for n in sys.modules if n.startswith(PACKAGE + ".")]:
            del sys.modules[name]
        _State.sources.clear()
        _State.executed.clear()
    _State.root = root
    if _State.finder is None:
        _State.finder = Finder()
        sys.meta_path.insert(0, _State.finder)


def installed_root() -> str:
    """Find the project root that `install` set.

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
        path: The Zestfile's path.
        source: The source to execute; the file is read from disk when it isn't given.

    Returns:
        The registered source.

    Raises:
        RuntimeError: `install` hasn't been called.
        OSError: The file can't be read.
    """
    root = installed_root()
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


def registered(path: str) -> ZestfileSource:
    """Find the source registered for the Zestfile at `path`.

    Args:
        path: The Zestfile's path.

    Returns:
        The registered source.

    Raises:
        RuntimeError: `install` hasn't been called.
        KeyError: No source is registered for the Zestfile.
    """
    return _State.sources[module_name(installed_root(), path)]


def is_executed(name: str) -> bool:
    """Say whether a Zestfile module has been executed.

    Args:
        name: The module's name.

    Returns:
        True when its Zestfile has run, to the end or not.
    """
    return name in _State.executed


def import_zestfile(path: str) -> ModuleType:
    """Execute a Zestfile as its module, once.

    Args:
        path: The Zestfile's path.

    Returns:
        The module.

    Raises:
        RuntimeError: `install` hasn't been called.
        UsageError: The Zestfile has a syntax error.
    """
    name = module_name(installed_root(), path)
    if name not in _State.sources:
        register(path)
    if name not in _State.executed:
        # an empty namespace made while importing a descendant stands in for this module until it runs
        sys.modules.pop(name, None)
    return importlib.import_module(name)


class Finder(importlib.abc.MetaPathFinder):
    """Finds `zest.zestfiles.*`.

    Only a module whose source has been registered runs its Zestfile; the packages above it are empty
    namespaces, so importing `a.b` doesn't run the Zestfile of `a`.
    """

    def find_spec(
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> importlib.machinery.ModuleSpec | None:
        """Return the spec that makes `fullname` a package, or None when it isn't under `zest.zestfiles`.

        Args:
            fullname: The module name being imported.
            path: The search path of the parent package. Unused.
            target: The module being reloaded, if any. Unused.

        Returns:
            A spec for a package whose loader runs the Zestfile if its source is registered, or None for a name outside
            the package, or for a name that has no registered source, no Zestfile and no directory.
        """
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
    """Loads the packages and Zestfile modules under `zest.zestfiles`."""

    def __init__(self, registered: ZestfileSource | None, zestfile: str | None) -> None:
        """Bind the loader to what it may run.

        Args:
            registered: The source registered for this module, or None for an empty namespace.
            zestfile: The Zestfile in the module's directory, which runs only once its source is registered.
        """
        self.registered = registered
        self.zestfile = zestfile  # the Zestfile in this directory, which runs only once registered

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        """Return None, so the default module object is created.

        Args:
            spec: The spec being loaded.
        """

    def exec_module(self, module: ModuleType) -> None:
        """Run the registered Zestfile in the module.

        An unregistered module is left as an empty namespace.

        Args:
            module: The module being created.
        """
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
    """Find where the bytecode with a key is kept, creating `.zest/` for it if there isn't one.

    The fast-path commands load Zestfiles too, and compiling each time would cost more than the budget
    allows (J48), so they keep bytecode here. `.zest/` is created by state.layout, which is imported only
    when it has to be made.

    Args:
        key: The hex digest that names the bytecode.

    Returns:
        The path; None when `.zest/` can't be created.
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
    """Compile a Zestfile, using cached bytecode when there is some.

    Args:
        found: The Zestfile's registered source.

    Returns:
        The code object.

    Raises:
        UsageError: The source has a syntax error.
    """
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
    """Write compiled bytecode atomically, ignoring a failure.

    Args:
        path: Where to keep the bytecode.
        data: The header and the marshalled code.
    """
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
