"""The import hook: cached bytecode per path, and parent packages as empty namespaces."""

import os
import sys

import pytest

from zest.core.errors import UsageError
from zest.frontend import importhook, loader, ownership


@pytest.fixture
def project(tmp_path):
    root = str(tmp_path.resolve())
    importhook.install(root)
    yield root
    importhook._State.root = None
    importhook._State.sources.clear()
    importhook._State.executed.clear()
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


def test_identical_zestfiles_get_code_with_their_own_file_name(project):
    text = "def t():\n    return 1\n"
    c = write(project, "c/Zestfile.py", text)
    d = write(project, "d/Zestfile.py", text)
    code_c = importhook._compile(importhook.register(c))
    code_d = importhook._compile(importhook.register(d))
    assert code_c.co_filename == c
    assert code_d.co_filename == d
    # and again, now that bytecode is cached for both
    assert importhook._compile(importhook.register(c)).co_filename == c
    assert importhook._compile(importhook.register(d)).co_filename == d


def test_a_moved_project_doesnt_reuse_bytecode_with_the_old_path(tmp_path):
    text = "x = 1\n"
    first = tmp_path / "one"
    second = tmp_path / "two"
    for root in (first, second):
        root.mkdir()
        (root / "Zestfile.py").write_text(text)
        importhook.install(str(root))
        path = str(root / "Zestfile.py")
        assert importhook._compile(importhook.register(path)).co_filename == path
    importhook._State.root = None


def test_a_traceback_of_a_failing_zestfile_names_that_file(project):
    text = "def t():\n    pass\n\nraise ValueError('boom')\n"
    paths = [write(project, f"{d}/Zestfile.py", text) for d in "cd"]
    for path in paths:
        ownership.reset()
        with pytest.raises(UsageError) as info:
            loader.load(project, path)
        message = str(info.value)
        assert f'File "{path}", line 4' in message
        assert "ValueError: boom" in message
        for other in paths:
            if other != path:
                assert other not in message


def test_importing_a_nested_zestfile_doesnt_run_its_ancestors(project):
    marker = os.path.join(project, "ran-a")
    write(project, "a/Zestfile.py", f"open({marker!r}, 'w').close()\n")
    b = write(project, "a/b/Zestfile.py", "def t():\n    pass\n")
    loaded = loader.load(project, b)
    assert "t" in loaded.tasks
    assert not os.path.exists(marker)
    parent = sys.modules["zest.zestfiles.a"]
    assert not hasattr(parent, "__file__") or parent.__file__ is None


def test_an_ancestor_runs_when_it_is_asked_for_after_its_descendant(project):
    marker = os.path.join(project, "ran-a")
    a = write(
        project,
        "a/Zestfile.py",
        f"open({marker!r}, 'w').close()\ndef up():\n    pass\n",
    )
    b = write(project, "a/b/Zestfile.py", "def t():\n    pass\n")
    loader.load(project, b)
    loaded = loader.load(project, a)
    assert os.path.exists(marker)
    assert "up" in loaded.tasks


def test_a_zestfile_runs_once_per_source(project):
    counter = os.path.join(project, "count")
    a = write(project, "Zestfile.py", f"open({counter!r}, 'a').write('x')\n")
    loader.load(project, a)
    loader.load(project, a)
    with open(counter) as f:
        assert f.read() == "x"


def test_creating_dot_zest_for_bytecode_excludes_it_from_backups(project, monkeypatch):
    from zest.platform import adapter

    excluded = []
    monkeypatch.setattr(adapter, "exclude_from_backup", excluded.append)
    path = write(project, "Zestfile.py", "x = 1\n")
    loader.load(project, path)
    assert excluded == [os.path.join(project, ".zest")]
    assert os.path.exists(os.path.join(project, ".zest", ".gitignore"))
    assert os.path.exists(os.path.join(project, ".zest", "CACHEDIR.TAG"))
    from zest.state import layout

    layout.ensure(project)
    assert excluded == [os.path.join(project, ".zest")]
