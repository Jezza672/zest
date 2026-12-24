"""Dependencies point down only (wiki Architecture §1)."""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "zest"

# Higher rank may import lower rank. core and state share a rank, so neither imports the other.
RANK = {"surfaces": 5, "session": 4, "exec": 3, "frontend": 2, "core": 1, "state": 1, "platform": 0}
# Who may use the platform adapters: state and exec, not core.
PLATFORM_USERS = {"state", "exec"}
# Entry modules and what they may reach.
ENTRY_ALLOWED = {
    "_worker": {"exec", "frontend", "state", "core", "platform"},
    "_job": {"exec", "frontend", "state", "core", "platform"},
    "_tidy": {"state", "platform"},
}


def package_of(path: Path) -> str:
    """'surfaces', 'core', ... for a module under a layer; its own name for a top-level module."""
    rel = path.relative_to(SRC)
    return rel.parts[0] if len(rel.parts) > 1 else rel.stem


def imported_packages(path: Path) -> set[str]:
    """The first-level zest subpackages or modules a file imports."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: resolve against this file's package
                base = list(path.relative_to(SRC).with_suffix("").parts[:-1])
                base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
                names = [".".join(["zest", *base, *(node.module.split(".") if node.module else [])])]
                if not node.module:
                    names = [f"{names[0]}.{a.name}" for a in node.names]
            else:
                names = [node.module or ""]
                if node.module == "zest":
                    names = [f"zest.{a.name}" for a in node.names]
        for name in names:
            parts = name.split(".")
            if parts[0] == "zest" and len(parts) > 1:
                found.add(parts[1])
    return found


MODULES = sorted(p for p in SRC.rglob("*.py"))


@pytest.mark.parametrize("path", MODULES, ids=lambda p: str(p.relative_to(SRC)))
def test_imports_point_down(path):
    me = package_of(path)
    for target in imported_packages(path):
        if target == me or target == "_version":
            continue
        if me in ENTRY_ALLOWED:
            assert target in ENTRY_ALLOWED[me], f"entry module {me} must not import zest.{target}"
        elif me in RANK:
            assert target in RANK, f"zest.{me} imports zest.{target}, which is not a layer"
            assert RANK[target] < RANK[me], f"zest.{me} must not import zest.{target}"
            if target == "platform":
                assert me in PLATFORM_USERS, f"zest.{me} must not import the platform adapters"
        # the public API (zest/__init__) may import only the frontend
        elif me == "__init__":
            assert target == "frontend", f"zest/__init__ must not import zest.{target}"


def test_every_layer_is_ranked():
    layers = {p.name for p in SRC.iterdir() if p.is_dir() and p.name != "__pycache__"}
    assert layers - {"zestfiles"} == set(RANK)


def test_core_and_state_do_not_see_each_other():
    for layer, other in (("core", "state"), ("state", "core")):
        for path in (SRC / layer).rglob("*.py"):
            assert other not in imported_packages(path), f"{path} imports zest.{other}"


def module_level_imports(path: Path) -> set[str]:
    """The `zest` modules a file imports when it is loaded: top-level imports outside `if TYPE_CHECKING:`."""
    found = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{a.name}" for a in node.names)
    return {name for name in found if name.split(".")[0] == "zest"}


# The session modules that the fast-path commands (the task list, `--help`, `--where`, completion) load.
FAST_PATH_SESSION = ["ports", "loading", "demands", "graphing", "fastpath", "placement"]
# Layers and modules that the fast path keeps off (J45).
HEAVY_PREFIXES = ("zest.exec.", "zest.state.")
# Session modules that run tasks or read the cache, and so import the executor or the state layer.
HEAVY_SESSION = [
    "invocation",
    "running",
    "planning",
    "explain",
    "items",
    "events",
    "workspace",
    "runlogs",
    "provenance",
    "cache",
    "clear",
    "pytest_session",
]


@pytest.mark.parametrize("name", FAST_PATH_SESSION)
def test_the_session_modules_the_fast_path_loads_import_no_executor_or_state_module(name):
    heavy = {m for m in module_level_imports(SRC / "session" / f"{name}.py") if m.startswith(HEAVY_PREFIXES)}
    assert not heavy, f"zest.session.{name} is on the fast path and imports {sorted(heavy)}"


# A module that holds no code, so there is nothing in it to check.
EMPTY_SESSION = ["__init__"]
SESSION_MODULES = sorted(path.stem for path in (SRC / "session").glob("*.py"))


def nested_imports(path: Path) -> list[int]:
    """The line numbers of the imports a file makes inside a function."""
    tree = ast.parse(path.read_text())
    return [
        node.lineno
        for func in ast.walk(tree)
        if isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(func)
        if isinstance(node, ast.Import | ast.ImportFrom)
    ]


def test_every_session_module_is_either_on_the_fast_path_or_one_that_runs_tasks_or_empty():
    assert sorted(FAST_PATH_SESSION + HEAVY_SESSION + EMPTY_SESSION) == SESSION_MODULES


@pytest.mark.parametrize("name", SESSION_MODULES)
def test_the_session_modules_import_everything_at_the_top(name):
    nested = nested_imports(SRC / "session" / f"{name}.py")
    assert not nested, f"zest.session.{name} imports inside a function at lines {nested}"


def test_every_import_inside_a_function_of_the_command_line_has_a_comment_that_says_why():
    path = SRC / "surfaces" / "cli.py"
    lines = path.read_text().splitlines()
    unexplained = []
    for lineno in nested_imports(path):
        above = lineno - 2
        while above >= 0 and (not lines[above].strip() or lines[above].lstrip().startswith(("import ", "from "))):
            above -= 1
        if not lines[above].lstrip().startswith("#"):
            unexplained.append(lineno)
    assert not unexplained, f"zest.surfaces.cli imports inside a function without a comment at lines {unexplained}"


def test_the_invocation_takes_only_the_result_types_from_the_job_protocol():
    taken = set()
    for node in ast.parse((SRC / "session" / "invocation.py").read_text()).body:
        if isinstance(node, ast.ImportFrom) and node.module == "zest.exec.protocol":
            taken.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module == "zest.exec":
            taken.update(f"module {a.name}" for a in node.names if a.name == "protocol")
        elif isinstance(node, ast.Import):
            taken.update(f"module {a.name}" for a in node.names if a.name == "zest.exec.protocol")
    assert taken <= {"ErrorInfo", "ResultEnvelope", "Status"}
