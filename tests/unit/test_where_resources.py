"""`--where` applies the same resource check as a run: a task no executor has the resources for is an error."""

import subprocess
import sys
from pathlib import Path

ZEST = str(Path(sys.executable).with_name("zest"))


def zest(cwd, *args):
    return subprocess.run([ZEST, *args], cwd=cwd, capture_output=True, text=True, timeout=120, check=False)


def project_with(tmp_path, zestfile):
    (tmp_path / "pyproject.toml").write_text("[tool.zest]\nlocal-resources = { gpu = 0 }\n")
    (tmp_path / "Zestfile.py").write_text(zestfile)
    return tmp_path


def test_where_names_a_task_that_uses_a_resource_the_machine_doesnt_have(tmp_path):
    project = project_with(
        tmp_path,
        """
from zest import uses

@uses(gpu=1)
def train():
    pass
""",
    )
    found = zest(project, "train", "--where")
    assert found.returncode != 0
    assert "train" in found.stderr and "`gpu`" in found.stderr


def test_a_source_a_sweep_needs_that_no_executor_has_room_for_is_reported_with_the_resource(tmp_path):
    project = project_with(
        tmp_path,
        """
from zest import each, source, uses

@source
@uses(gpu=1)
def seeds():
    return [1, 2]

def sim(seed: int = each(seeds)):
    pass
""",
    )
    found = zest(project, "sim", "--where")
    assert found.returncode != 0
    assert "`seeds` can't start: no executor has room for what it uses" in found.stderr
    assert "gpu=1" in found.stderr
