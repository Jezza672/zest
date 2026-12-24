"""What a real `zest` invocation records in `.zest/` about the cache: the usage record, the logs, and the history
that restoring an entry keeps (wiki Architecture §6, *Usage, eviction and the tidy-up*)."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from zest.state import history, layout, tidy, usage

ZEST = str(Path(sys.executable).with_name("zest"))
DAY = tidy.DAY

ZESTFILE = """
import time
from zest import Out

def alpha(*, out: Out):
    print("ALPHA-LOG-77")
    time.sleep(0.2)
    (out / "a.bin").write_text("a" * 5000)
"""


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    (root / "Zestfile.py").write_text(ZESTFILE)
    return root


def zest(root, *args):
    env = {**os.environ, "HOME": str(root.parent), "NO_COLOR": "1", "COLUMNS": "200"}
    done = subprocess.run([ZEST, *args], cwd=root, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout


def records(root):
    """The usage records the invocations left, oldest first."""
    lay = layout.Layout(str(root))
    found = [record for record in map(usage.read, usage.unfolded(lay)) if record is not None]
    assert len(found) == len(usage.unfolded(lay))
    return sorted(found, key=lambda r: r.invocation)


def test_a_run_records_what_it_stored_how_long_it_took_and_its_log(project):
    zest(project, "alpha")
    (first,) = records(project)
    (added,) = first.added
    assert added.ran and added.duration >= 0.2 and added.size > 0
    assert added.entry.partition("/")[0] in dict(first.tasks)
    assert first.used == ()
    ((log_id, charged),) = first.logs_added
    stored = project / ".zest" / "logs" / log_id
    assert stored.is_file() and charged == (stored.stat().st_size + 4095) // 4096 * 4096


def test_a_hit_records_the_time_it_saved_and_the_totals_and_the_report_show_it(project):
    zest(project, "alpha")
    zest(project, "alpha")
    first, second = records(project)
    (used,) = second.used
    assert used.entry == first.added[0].entry
    assert used.saved >= 0.2
    assert second.added == () and second.logs_added == ()
    found = usage.current(layout.Layout(str(project)))
    ((_, totals),) = [(n, t) for n, t in found.items() if n != usage.LOGS]
    assert totals.saved >= 0.2 and totals.ran == 1 and totals.ran_seconds >= 0.2
    line = next(l for l in zest(project, "--cache").splitlines() if "alpha" in l)
    assert re.search(r"saved 0\.[2-9]s", line), line


def test_running_a_task_again_with_rerun_charges_its_entry_once(project):
    zest(project, "alpha")
    zest(project, "--rerun", "alpha")
    zest(project, "--rerun", "alpha")
    totals = [t for n, t in usage.current(layout.Layout(str(project))).items() if n != usage.LOGS]
    assert [(t.entries, t.ran) for t in totals] == [(1, 3)]
    on_disk = sum(
        p.stat().st_size for p in (project / ".zest" / "cache").rglob("*") if p.is_file()
    )  # the entry is a single small file
    assert totals[0].size == (on_disk + 4095) // 4096 * 4096
    assert "1 entry" in zest(project, "--cache")


def test_history_whose_entry_was_restored_today_stays_when_the_history_is_over_eight_weeks_old(project):
    zest(project, "alpha")
    lay = layout.Layout(str(project))
    (path,) = history.files(lay)
    old = time.time() - 57 * DAY
    os.utime(path, (old, old))
    for each in (project / ".zest" / "cache").rglob("*"):
        if each.is_file():
            os.utime(each, (old, old))
    zest(project, "alpha")  # a hit, which uses the entry again
    tidy.run_exclusive(str(project), time.time())
    assert os.path.exists(path), "the assignment was restored from the cache today"


def test_history_whose_entry_nothing_used_for_eight_weeks_goes(project):
    zest(project, "alpha")
    lay = layout.Layout(str(project))
    (path,) = history.files(lay)
    old = time.time() - 57 * DAY
    os.utime(path, (old, old))
    for each in (project / ".zest" / "cache").rglob("*"):
        if each.is_file():
            os.utime(each, (old, old))
    tidy.run_exclusive(str(project), time.time())
    assert not os.path.exists(path)
