"""Finding the Zestfile and the project root (wiki Architecture §2)."""

import pytest

from zest.core.errors import UsageError
from zest.frontend import locate


def test_nearest_zestfile_is_found_above_the_current_directory(tmp_path):
    (tmp_path / "Zestfile.py").write_text("")
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    assert locate.nearest_zestfile(str(deep)) == str(tmp_path / "Zestfile.py")


def test_the_nearer_zestfile_wins(tmp_path):
    (tmp_path / "Zestfile.py").write_text("")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "Zestfile.py").write_text("")
    assert locate.nearest_zestfile(str(tmp_path / "a")) == str(tmp_path / "a" / "Zestfile.py")


def test_no_zestfile(tmp_path):
    assert locate.nearest_zestfile(str(tmp_path)) is None


def test_path_task_names_a_directory_relative_to_the_current_one(tmp_path):
    (tmp_path / "cores").mkdir()
    (tmp_path / "cores" / "Zestfile.py").write_text("")
    assert locate.zestfile_at("cores", str(tmp_path)) == str(tmp_path / "cores" / "Zestfile.py")
    with pytest.raises(UsageError):
        locate.zestfile_at("missing", str(tmp_path))


def test_project_root_prefers_pyproject_over_git(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "pyproject.toml").write_text("")
    (tmp_path / "sub" / "z").mkdir()
    (tmp_path / "sub" / "z" / "Zestfile.py").write_text("")
    assert locate.project_root(str(tmp_path / "sub" / "z" / "Zestfile.py")) == str(tmp_path / "sub")


def test_project_root_falls_back_to_git_then_the_zestfile_directory(tmp_path):
    (tmp_path / "repo" / "x").mkdir(parents=True)
    (tmp_path / "repo" / ".git").mkdir()
    assert locate.project_root(str(tmp_path / "repo" / "x" / "Zestfile.py")) == str(tmp_path / "repo")
    (tmp_path / "bare").mkdir()
    assert locate.project_root(str(tmp_path / "bare" / "Zestfile.py")) == str(tmp_path / "bare")
