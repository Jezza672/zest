"""The settings the scheduler uses: `cpus` and `local-resources`, from flags, the environment and files."""

import os

import pytest

from zest.core.errors import UsageError
from zest.core.resources import CPUS
from zest.frontend.settings import Settings
from zest.session.placement import local_capacity


def settings(root, flags=None, environ=None):
    return Settings(str(root), flags or {}, environ or {})


def test_cpus_default_to_the_cpus_of_the_machine(tmp_path):
    assert settings(tmp_path).cpus() == (os.process_cpu_count() or 1)


def test_cpus_come_from_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.zest]\ncpus = 3\n")
    assert settings(tmp_path).cpus() == 3


def test_local_toml_beats_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.zest]\ncpus = 3\n")
    (tmp_path / "zest.local.toml").write_text("[tool.zest]\ncpus = 2\n")
    assert settings(tmp_path).cpus() == 2


def test_the_environment_beats_the_files(tmp_path):
    (tmp_path / "zest.local.toml").write_text("[tool.zest]\ncpus = 2\n")
    assert settings(tmp_path, environ={"ZEST_CPUS": "5"}).cpus() == 5


def test_the_flag_beats_the_environment(tmp_path):
    assert settings(tmp_path, flags={"cpus": "7"}, environ={"ZEST_CPUS": "5"}).cpus() == 7


def test_a_setting_a_place_doesnt_set_falls_through_to_the_next(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.zest]\ncpus = 3\ncache-size = "1GB"\n')
    (tmp_path / "zest.local.toml").write_text('[tool.zest]\ncache-size = "2GB"\n')
    assert settings(tmp_path).cpus() == 3


@pytest.mark.parametrize("text", ["0", "-1", "2.5", '"many"', "true"])
def test_cpus_that_are_not_a_whole_number_of_at_least_one_are_refused(tmp_path, text):
    with pytest.raises(UsageError, match="`-j` has to be a whole number of at least 1"):
        settings(tmp_path, flags={"cpus": text}).cpus()


def test_cpus_from_a_file_that_are_not_a_whole_number_are_refused_by_setting_name(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.zest]\ncpus = 0\n")
    with pytest.raises(UsageError, match="`cpus` has to be a whole number of at least 1"):
        settings(tmp_path).cpus()


def test_a_flag_that_isnt_a_value_is_refused_with_its_text(tmp_path):
    with pytest.raises(UsageError, match="`-j` isn't a valid value: 'x y'.*give a whole number of at least 1"):
        settings(tmp_path, flags={"cpus": "x y"}).cpus()


def test_local_resources_is_a_table_in_a_file(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.zest]\nlocal-resources = { mem_gb = 16, gpu = 0 }\n")
    assert settings(tmp_path).local_resources() == {"mem_gb": 16, "gpu": 0}


def test_local_resources_is_a_toml_inline_table_in_the_environment(tmp_path):
    found = settings(tmp_path, environ={"ZEST_LOCAL_RESOURCES": "{ mem_gb = 16 }"}).local_resources()
    assert found == {"mem_gb": 16}


def test_no_local_resources_means_none(tmp_path):
    assert settings(tmp_path).local_resources() == {}


@pytest.mark.parametrize("text", ["{ mem_gb = -1 }", '{ mem_gb = "a lot" }', "4"])
def test_local_resources_that_are_not_a_table_of_whole_numbers_are_refused(tmp_path, text):
    with pytest.raises(UsageError, match="`local-resources` has to be a table"):
        settings(tmp_path, environ={"ZEST_LOCAL_RESOURCES": text}).local_resources()


def test_a_file_that_isnt_toml_is_refused_with_its_path(tmp_path):
    (tmp_path / "zest.local.toml").write_text("cpus = = 3")
    with pytest.raises(UsageError, match="zest.local.toml"):
        settings(tmp_path).cpus()


def test_the_local_capacity_has_the_cpus_of_the_flag_and_the_other_resources(tmp_path, monkeypatch):
    monkeypatch.delenv("ZEST_CPUS", raising=False)
    monkeypatch.delenv("ZEST_LOCAL_RESOURCES", raising=False)
    (tmp_path / "pyproject.toml").write_text("[tool.zest]\ncpus = 2\nlocal-resources = { gpu = 0 }\n")
    capacity = local_capacity(settings(tmp_path, {"cpus": "6"}))
    assert capacity.limits == {"gpu": 0, CPUS: 6} and capacity.max_jobs == 6


def test_a_misspelled_name_in_the_zestfiles_settings_is_reported_whichever_place_sets_the_value(tmp_path):
    (tmp_path / "Zestfile.py").write_text("from zest import settings\n\nsettings(cpu=2)\n")
    for read in (Settings.cpus, Settings.cache_size, Settings.output_dir):
        found = Settings(str(tmp_path), {"cpus": "3"}, {"ZEST_CACHE_SIZE": "1GB", "ZEST_OUTPUT_DIR": "o"})
        with pytest.raises(UsageError, match="no setting `cpu`. Did you mean `cpus`"):
            read(found)
