"""Settings from the five places, sizes, and where each place is read (wiki Architecture §3, *Settings*)."""

import sys
import textwrap

import pytest

from zest.core.errors import UsageError
from zest.frontend import importhook
from zest.frontend.settings import DEFAULT_CACHE_SIZE, Settings, parse_size


@pytest.fixture
def root(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    yield tmp_path
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()
    importhook._State.executed.clear()


def settings(root, flags=None, environ=None):
    return Settings(str(root), flags or {}, environ or {})


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))


def all_places(root):
    """`cpus` is 1 in pyproject.toml, 2 in the Zestfile and 3 in zest.local.toml."""
    write(root / "pyproject.toml", "[tool.zest]\ncpus = 1\n")
    write(root / "Zestfile.py", "from zest import settings\n\nsettings(cpus=2)\n")
    write(root / "zest.local.toml", "[tool.zest]\ncpus = 3\n")


def test_pyproject_is_the_last_place(root):
    write(root / "pyproject.toml", "[tool.zest]\ncpus = 1\n")
    assert settings(root).cpus() == 1


def test_the_root_zestfile_beats_pyproject(root):
    write(root / "pyproject.toml", "[tool.zest]\ncpus = 1\n")
    write(root / "Zestfile.py", "from zest import settings\n\nsettings(cpus=2)\n")
    assert settings(root).cpus() == 2


def test_local_toml_beats_the_zestfile(root):
    all_places(root)
    assert settings(root).cpus() == 3


def test_the_environment_beats_local_toml(root):
    all_places(root)
    assert settings(root, environ={"ZEST_CPUS": "4"}).cpus() == 4


def test_the_flag_beats_the_environment(root):
    all_places(root)
    assert settings(root, flags={"cpus": "5"}, environ={"ZEST_CPUS": "4"}).cpus() == 5


def test_a_setting_a_higher_place_doesnt_set_falls_through(root):
    all_places(root)
    write(root / "zest.local.toml", '[tool.zest]\ncache-size = "50GB"\n')
    assert settings(root).cpus() == 2
    assert settings(root).cache_size() == 50_000_000_000


def test_the_zestfile_is_executed_even_when_a_higher_place_sets_the_setting(root):
    write(root / "Zestfile.py", "raise RuntimeError('executed')\n")
    with pytest.raises(UsageError, match="couldn't load"):
        settings(root, environ={"ZEST_CPUS": "4"}).cpus()


def test_a_zestfile_that_fails_to_load_is_a_usage_error_when_settings_need_it(root):
    write(root / "Zestfile.py", "raise RuntimeError('broken')\n")
    with pytest.raises(UsageError, match="couldn't load"):
        settings(root).cpus()


def test_a_zestfile_below_the_root_is_not_read(root):
    write(root / "sub" / "Zestfile.py", "from zest import settings\n\nsettings(cpus=7)\n")
    write(root / "sub" / "zest.local.toml", "[tool.zest]\ncpus = 6\n")
    write(root / "pyproject.toml", "[tool.zest]\ncpus = 1\n")
    assert settings(root).cpus() == 1


def test_a_zestfile_settings_name_is_written_with_underscores(root):
    write(
        root / "Zestfile.py",
        'from zest import settings\n\nsettings(cache_size="20GB", local_resources={"mem_gb": 8})\n',
    )
    found = settings(root)
    assert found.cache_size() == 20_000_000_000
    assert found.local_resources() == {"mem_gb": 8}


def test_an_unknown_name_in_settings_is_refused_with_a_suggestion(root):
    write(root / "Zestfile.py", "from zest import settings\n\nsettings(cpu=2)\n")
    with pytest.raises(UsageError, match="no setting `cpu`. Did you mean `cpus`"):
        settings(root).cpus()


def test_the_local_toml_top_level_is_not_a_setting(root):
    write(root / "zest.local.toml", "cpus = 9\n")
    write(root / "pyproject.toml", "[tool.zest]\ncpus = 1\n")
    assert settings(root).cpus() == 1


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("500MB", 500_000_000),
        ("20GB", 20_000_000_000),
        ("150KB", 150_000),
        ("2tb", 2_000_000_000_000),
        ("1.5GB", 1_500_000_000),
        (" 20 GB ", 20_000_000_000),
        ("150000", 150_000),
        ("0", 0),
        ("7B", 7),
    ],
)
def test_sizes_are_a_number_and_a_unit_or_plain_bytes(text, size):
    assert parse_size(text) == size


@pytest.mark.parametrize("text", ["", "GB", "20XB", "-1GB", "1e3", "twenty"])
def test_text_that_isnt_a_size_is_refused(text):
    assert parse_size(text) is None


def test_a_size_in_pyproject_is_text_or_a_number_of_bytes(root):
    write(root / "pyproject.toml", '[tool.zest]\ncache-size = "500MB"\n')
    assert settings(root).cache_size() == 500_000_000
    write(root / "pyproject.toml", "[tool.zest]\ncache-size = 150000\n")
    assert settings(root).cache_size() == 150_000


def test_a_size_in_the_environment_is_plain_text(root):
    assert settings(root, environ={"ZEST_CACHE_SIZE": "20GB"}).cache_size() == 20_000_000_000
    assert settings(root, environ={"ZEST_CACHE_SIZE": "150000"}).cache_size() == 150_000


def test_the_cache_size_default_is_5gb(root):
    assert settings(root).cache_size() == DEFAULT_CACHE_SIZE == 5_000_000_000


@pytest.mark.parametrize("value", ['"lots"', '"-5"', "true", '"1.5.2"', "[1]"])
def test_a_cache_size_that_isnt_a_size_is_refused(root, value):
    write(root / "pyproject.toml", f"[tool.zest]\ncache-size = {value}\n")
    with pytest.raises(UsageError, match="`cache-size` has to be a size"):
        settings(root).cache_size()


def test_local_resources_from_an_inline_table_in_the_environment(root):
    assert settings(root, environ={"ZEST_LOCAL_RESOURCES": "{ mem_gb = 16 }"}).local_resources() == {"mem_gb": 16}


def test_local_resources_in_the_environment_beat_the_files(root):
    write(root / "pyproject.toml", "[tool.zest]\nlocal-resources = { mem_gb = 4 }\n")
    assert settings(root, environ={"ZEST_LOCAL_RESOURCES": "{ mem_gb = 16 }"}).local_resources() == {"mem_gb": 16}


def test_the_variable_name_has_underscores_for_hyphens(root):
    assert settings(root, environ={"ZEST_OUTPUT_DIR": "built"}).output_dir() == "built"
    assert settings(root, environ={"ZEST_SCRATCH_DIR": "/tmp/s"}).scratch_dir() == "/tmp/s"


def test_the_output_dir_default_is_zest_out(root):
    assert settings(root).output_dir() == "zest-out"


def test_the_scratch_dir_is_none_without_a_setting(root):
    assert settings(root).scratch_dir() is None


def test_a_relative_scratch_dir_is_made_absolute(root):
    found = settings(root, environ={"ZEST_SCRATCH_DIR": "tmp"}).scratch_dir()
    assert found is not None and found.endswith("/tmp") and found.startswith("/")


def test_an_output_dir_that_isnt_text_is_refused(root):
    write(root / "pyproject.toml", "[tool.zest]\noutput-dir = 3\n")
    with pytest.raises(UsageError, match="`output-dir` has to be a path"):
        settings(root).output_dir()
