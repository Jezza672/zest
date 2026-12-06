"""Ownership, the transformation and the import hook."""

import ast
import sys
import textwrap
from pathlib import Path

import pytest

from zest.frontend import importhook, loader, lower, ownership, transform


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    yield root
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return str(path)


def test_the_transformation_keeps_line_numbers_and_adds_no_names():
    source = textwrap.dedent('''\
        from zest import hidden

        def public():
            """doc"""
            return 1

        @hidden
        def decorated():
            pass

        def _private():
            pass

        class C:
            def method(self):
                pass
    ''')
    tree = transform.transform(ast.parse(source))
    defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert len(defs["public"].decorator_list) == 1
    assert len(defs["decorated"].decorator_list) == 2
    assert defs["decorated"].decorator_list[0] is not None
    assert defs["_private"].decorator_list == []
    assert defs["public"].lineno == 3 and defs["decorated"].lineno == 8
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not any(n.startswith("zest") or n == "_implicit" for n in names)  # reached through __import__


def test_a_task_is_an_object_from_the_line_after_its_def(project):
    path = write(
        project / "Zestfile.py",
        '''
        def build():
            """Build it."""

        build_name = build.name
        build_is_task = type(build).__name__

        def _helper():
            return 7

        helper_result = _helper()
    ''',
    )
    loaded = loader.load(str(project), path)
    assert loaded.module.build_name == "build"
    assert loaded.module.build_is_task == "TaskDecl"
    assert loaded.module.helper_result == 7
    assert list(loaded.tasks) == ["build"]


def test_only_tasks_the_zestfile_owns_are_listed(project):
    write(
        project / "other.py",
        """
        def plain():
            pass
    """,
    )
    path = write(
        project / "Zestfile.py",
        """
        from other import plain
        from zest import hidden

        def mine():
            pass

        @hidden
        def quiet():
            pass

        @hidden
        def _internal():
            pass
    """,
    )
    sys.path.insert(0, str(project))
    try:
        loaded = loader.load(str(project), path)
    finally:
        sys.path.remove(str(project))
    assert list(loaded.tasks) == ["mine", "quiet"]
    specs = lower.lower(loaded)
    assert specs["quiet"].hidden and not specs["mine"].hidden


def test_lowering_gives_stable_ids_and_cleaned_docstrings(project):
    path = write(
        project / "Zestfile.py",
        '''
        def build():
            """Build the thing.

            More detail
            on two lines.
            """
    ''',
    )
    spec = lower.lower(loader.load(str(project), path))["build"]
    assert spec.full_path == f"{path}:build"
    assert spec.locator.module == "zest.zestfiles.__root__"
    assert spec.summary == "Build the thing."
    assert spec.doc == "Build the thing.\n\nMore detail\non two lines."
    assert spec.id == __import__("zest.core.ir", fromlist=["task_id"]).task_id(spec.full_path)


def test_module_names_come_from_the_project_relative_path(project):
    assert importhook.module_name(str(project), str(project / "Zestfile.py")) == "zest.zestfiles.__root__"
    assert importhook.module_name(str(project), str(project / "cores" / "cpu" / "Zestfile.py")) == (
        "zest.zestfiles.cores.cpu"
    )
    assert importhook.module_name(str(project), str(project / "my core" / "Zestfile.py")) == (
        "zest.zestfiles.my_x20_core"
    )
    outside = str(project.parent / "shared" / "Zestfile.py")
    assert importhook.module_name(str(project), outside) == "zest.zestfiles.__up__.shared"


def test_nested_zestfiles_and_directories_without_one_import_by_name(project):
    write(
        project / "cores" / "cpu" / "Zestfile.py",
        """
        def build():
            pass
    """,
    )
    path = str(project / "cores" / "cpu" / "Zestfile.py")
    loaded = loader.load(str(project), path)
    assert loaded.module_name == "zest.zestfiles.cores.cpu"
    assert list(loaded.tasks) == ["build"]


def test_a_snapshot_runs_instead_of_the_file_on_disk(project):
    path = write(
        project / "Zestfile.py",
        """
        def old():
            pass
    """,
    )
    snapshot = Path(path).read_bytes()
    digest = importhook.ZestfileSource(path, snapshot).digest
    write(
        project / "Zestfile.py",
        """
        def new():
            pass
    """,
    )
    loaded = loader.load_snapshot(str(project), path, digest, snapshot)
    assert list(loaded.tasks) == ["old"]


def test_cached_bytecode_is_used_and_leaves_no_pycache(project):
    path = write(
        project / "Zestfile.py",
        """
        def build():
            pass
    """,
    )
    loader.load(str(project), path)
    pyc = list((project / ".zest" / "code" / "pyc").glob("*.pyc"))
    assert len(pyc) == 1
    assert not (project / "__pycache__").exists()
    assert (project / ".zest" / ".gitignore").read_text() == "*\n"
    sys.modules.pop(importhook.module_name(str(project), path))
    importhook._State.sources.clear()
    loader.load(str(project), path)  # second load reads the bytecode
    assert len(list((project / ".zest" / "code" / "pyc").glob("*.pyc"))) == 1


def test_an_exception_in_a_zestfile_is_reported_with_its_path(project):
    from zest.core.errors import UsageError

    path = write(
        project / "Zestfile.py",
        """
        raise RuntimeError("broken")
    """,
    )
    with pytest.raises(UsageError, match="broken"):
        loader.load(str(project), path)


def test_code_runs_in_the_zestfiles_directory(project, tmp_path):
    import os

    path = write(
        project / "sub" / "Zestfile.py",
        """
        import os
        where = os.getcwd()
    """,
    )
    before = os.getcwd()
    loaded = loader.load(str(project), path)
    assert os.path.realpath(loaded.module.where) == os.path.realpath(str(project / "sub"))
    assert os.getcwd() == before


def test_ownership_is_the_nearest_module_level_frame(project):
    """A plugin function called at a Zestfile's top level makes objects the Zestfile owns; a plugin's own
    top level makes objects nobody owns, even when a Zestfile's import triggered it."""
    write(
        project / "plugin.py",
        """
        from zest import hidden

        def make():
            def fn():
                pass
            return hidden(fn)

        top_level_task = make()
    """,
    )
    path = write(
        project / "Zestfile.py",
        """
        import plugin
        from plugin import top_level_task

        made_here = plugin.make()
        also_here = plugin.make()
    """,
    )
    sys.path.insert(0, str(project))
    try:
        loaded = loader.load(str(project), path)
    finally:
        sys.path.remove(str(project))
        sys.modules.pop("plugin", None)
    module = loaded.module
    assert module.made_here.owner == loaded.module_name
    assert module.top_level_task.owner is None
    assert list(loaded.tasks) == ["made_here", "also_here"]
    assert module.made_here.index != module.also_here.index


def test_creation_indexes_count_per_owner():
    ownership.reset()
    assert [ownership.next_index("a"), ownership.next_index("a"), ownership.next_index("b")] == [0, 1, 0]
    ownership.reset("a")
    assert ownership.next_index("a") == 0
    ownership.reset()
