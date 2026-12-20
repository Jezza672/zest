"""Locating the project and loading its Zestfiles (wiki Architecture §1, *Lifecycle of an invocation*, steps 2
and 3), and the workspace that opens `.zest/` on demand."""

import sys

import pytest

from zest.core.errors import UsageError
from zest.core.resources import CPUS, Capacity
from zest.exec import procs
from zest.frontend import importhook
from zest.session import loading
from zest.session import workspace as session_workspace
from zest.surfaces import args as argmod

ONE_CPU = Capacity({CPUS: 1})


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "Zestfile.py").write_text("def synth(): pass\ndef sim(): pass\n")
    yield tmp_path
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def test_the_project_is_the_nearest_zestfile_and_its_root(project):
    (project / "sub").mkdir()
    found = loading.locate_project(argmod.parse(["synth"]), str(project / "sub"))
    assert found == loading.Project(str(project / "sub"), str(project / "Zestfile.py"), str(project))


def test_a_directory_without_a_zestfile_above_it_says_how_to_name_one(tmp_path):
    with pytest.raises(UsageError, match="no Zestfile.py in .* or any directory above it"):
        loading.locate_project(argmod.parse(["synth"]), str(tmp_path))


def test_each_requested_task_appears_once_with_the_name_as_typed(project):
    args = argmod.parse(["synth", "sim", "synth"])
    located = loading.locate_project(args, str(project))
    zestfiles = loading.load(located, args, loading.project_settings(located, args))
    assert [text for text, _ in zestfiles.wanted(args.tasks)] == ["synth", "sim"]


def test_the_loaded_zestfiles_keep_the_settings_they_were_given_with_the_jobs_flag_as_cpus(project):
    args = argmod.parse(["-j", "3", "synth"])
    located = loading.locate_project(args, str(project))
    settings = loading.project_settings(located, args)
    assert loading.load(located, args, settings).settings is settings
    assert settings.flags == {"cpus": "3"}


def test_a_task_named_with_a_directory_is_requested_as_typed_and_named_that_way(project):
    (project / "d").mkdir()
    (project / "d" / "Zestfile.py").write_text("def synth(): pass\n")
    args = argmod.parse(["d:synth", "synth", "d:synth"])
    located = loading.locate_project(args, str(project))
    zestfiles = loading.load(located, args, loading.project_settings(located, args))
    wanted = zestfiles.wanted(args.tasks)
    assert [text for text, _ in wanted] == ["d:synth", "synth"]
    assert [zestfiles.typed_name(spec) for _, spec in wanted] == ["d:synth", "synth"]


def test_the_nearest_zestfile_gives_the_default_tasks(project):
    args = argmod.parse(["synth"])
    located = loading.locate_project(args, str(project))
    zestfiles = loading.load(located, args, loading.project_settings(located, args))
    assert set(zestfiles.default_specs()) == {"synth", "sim"}
    assert zestfiles.nearest_loaded() is zestfiles.files[str(project / "Zestfile.py")]


def test_an_unknown_task_suggests_a_close_name(project):
    args = argmod.parse(["synt"])
    located = loading.locate_project(args, str(project))
    zestfiles = loading.load(located, args, loading.project_settings(located, args))
    with pytest.raises(UsageError, match="unknown task `synt`. Did you mean `synth`"):
        zestfiles.specs_for(args.tasks)


def test_will_execute_names_tasks_and_no_flag_that_answers_without_running_them():
    from zest.session import ports

    assert ports.will_execute(argmod.parse(["synth"]))
    assert not ports.will_execute(argmod.parse([]))
    for flag in ("--help", "--list", "--where", "--plan", "--log"):
        assert not ports.will_execute(argmod.parse(["synth", flag]))


def test_rerun_applies_to_every_task_or_the_ones_listed(project):
    from zest.session import ports

    args = argmod.parse(["synth"])
    located = loading.locate_project(args, str(project))
    zestfiles = loading.load(located, args, loading.project_settings(located, args))
    synth = zestfiles.default_specs()["synth"]
    assert not ports.rerun_for(argmod.parse(["synth"]), synth)
    assert ports.rerun_for(argmod.parse(["synth", "--rerun"]), synth)
    assert ports.rerun_for(argmod.parse(["synth", "--rerun=synth,sim"]), synth)
    assert not ports.rerun_for(argmod.parse(["synth", "--rerun=sim"]), synth)


@pytest.fixture
def executors(monkeypatch):
    """Replaces the workspace's executor with one that records the `stop` it is closed with, and keeps the test
    process from becoming a subreaper or stopping its own descendants."""
    stops = []

    class Executor:
        settled = True

        def __init__(self, *args):
            pass

        def prestart(self):
            pass

        def close(self, stop=False):
            stops.append(stop)

    monkeypatch.setattr(session_workspace, "LocalExecutor", Executor)
    monkeypatch.setattr(procs, "subreap", lambda: False)
    monkeypatch.setattr(procs, "stop_orphans", lambda *a, **k: None)
    return stops


def test_a_workspace_creates_nothing_until_its_executor_is_used(tmp_path, executors):
    with session_workspace.Workspace(str(tmp_path), ONE_CPU) as workspace:
        assert not workspace.exists
        assert workspace.executor is workspace.executor
        assert workspace.exists
        assert (tmp_path / ".zest" / "live" / workspace.id).exists()
    assert not (tmp_path / ".zest" / "live" / workspace.id).exists()
    assert (tmp_path / ".zest" / "usage" / workspace.id).exists()
    assert executors == [False]


def test_a_workspace_left_by_an_interrupt_closes_its_executor_with_stop(tmp_path, executors):
    with pytest.raises(KeyboardInterrupt), session_workspace.Workspace(str(tmp_path), ONE_CPU) as workspace:
        workspace.executor  # noqa: B018 -- starts the executor
        raise KeyboardInterrupt
    assert executors == [True]


def test_a_workspace_whose_executor_was_never_used_writes_no_usage_record(tmp_path):
    with session_workspace.Workspace(str(tmp_path), ONE_CPU) as workspace:
        pass
    assert not (tmp_path / ".zest").exists()
    assert workspace.used == [] and workspace.stored == []
