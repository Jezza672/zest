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
