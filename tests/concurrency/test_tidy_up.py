"""The tidy-up as processes: one at a time across processes, and started by an invocation that finds one due (wiki
Architecture §6, *Usage, eviction and the tidy-up*; J35)."""

import os
import subprocess
import sys
import time

import pytest

from zest.state import layout, tidy, usage

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the concurrency tests are Linux only")

ZESTFILE = """
    from zest import Out

    def alpha(*, out: Out):
        (out / "a.txt").write_text("a")
"""

TIDY_WAIT = "4"
"""How many seconds a tidy-up that is watching a heartbeat from another machine waits, which holds its claim."""


def start_tidy(root, env):
    return subprocess.Popen(
        [sys.executable, "-m", "zest._tidy", str(root)],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def record(lay, name, size=4096):
    usage.write(lay, usage.UsageRecord(name, added=(usage.Added(f"t/{name}", size, 1.0),), tasks=(("t", "/p:t"),)))


def foreign_beat(lay):
    """A heartbeat that another machine wrote, which makes a tidy-up watch before it judges what is alive."""
    os.makedirs(lay.live, exist_ok=True)
    with open(os.path.join(lay.live, f"{int((time.time() - 5) * 1e9):x}-3e7"), "w") as f:
        f.write("pid 999\nhost elsewhere\nboot other-boot\nnamespace other-ns\ncounter 0\n")


def test_a_second_tidy_up_process_leaves_the_work_to_the_one_that_holds_the_claim(project):
    project.zestfile(ZESTFILE)
    assert project.run("alpha")[0] == 0
    lay = layout.Layout(str(project.root))
    foreign_beat(lay)
    record(lay, "first")
    os.makedirs(lay.trash, exist_ok=True)
    (project.root / ".zest" / "trash" / "one").write_text("x")
    env = {**project.env, tidy.WAIT_VARIABLE: TIDY_WAIT}
    first = start_tidy(project.root, env)
    try:
        project.wait_for(
            lambda: (
                not [n for n in usage.unfolded(lay)]
                and not os.listdir(lay.trash)
                and project.claims.exists()
                and any(project.claims.glob("c-*"))
            ),
            "the first tidy-up to hold its claim and fold",
        )
        record(lay, "second")
        (project.root / ".zest" / "trash" / "two").write_text("x")
        second = start_tidy(project.root, env)
        _, err = second.communicate(timeout=60)
        assert second.returncode == 0, err
        assert [os.path.basename(p) for p in usage.unfolded(lay)] == ["second"], "the second one folded nothing"
        assert os.listdir(lay.trash) == ["two"], "the second one emptied nothing"
        assert first.poll() is None, "the first one is still working"
    finally:
        _, err = first.communicate(timeout=60)
    assert first.returncode == 0, err
    assert tidy.last_tidied(lay) > layout.created_at(lay)
    assert not list(project.claims.glob("c-*")), "the claim is given back"
    assert [n for n in os.listdir(lay.live) if n.startswith("tidy-")] == []
    assert usage.read_totals(lay)["t"].entries == 1, "only the record the first one folded is in the totals"


def test_two_tidy_up_processes_started_together_count_each_record_once(project):
    project.zestfile(ZESTFILE)
    assert project.run("alpha")[0] == 0
    lay = layout.Layout(str(project.root))
    for i in range(usage.BATCH + 50):
        record(lay, f"r{i:04d}")
    env = {**project.env, tidy.WAIT_VARIABLE: "0"}
    both = [start_tidy(project.root, env), start_tidy(project.root, env)]
    for each in both:
        _, err = each.communicate(timeout=120)
        assert each.returncode == 0, err
    assert usage.unfolded(lay) == [] and os.listdir(lay.sub("usage")) == []
    assert usage.read_totals(lay)["t"].entries == usage.BATCH + 50


def test_an_invocation_that_finds_a_tidy_up_due_starts_one_that_ends_before_the_next_invocation_needs_one(project):
    project.zestfile(ZESTFILE)
    assert project.run("alpha")[0] == 0
    lay = layout.Layout(str(project.root))
    assert usage.unfolded(lay), "the first invocation left its usage record"
    (project.root / ".zest" / "state" / "probed").write_text(f"created {time.time() - 3 * tidy.DAY}\n")
    env = {tidy.TEST_VARIABLE: "1", tidy.WAIT_VARIABLE: "0"}
    code, _, err = project.run("alpha", env=env)
    assert code == 0, err
    assert usage.unfolded(lay) == [], "the tidy-up folded the records, so the invocation waited for it"
    assert tidy.last_tidied(lay) > time.time() - 120
    assert not [n for n in os.listdir(lay.live) if n.startswith("tidy-")]
    when = os.stat(tidy.tidied_path(lay)).st_mtime
    assert project.run("alpha", env=env)[0] == 0
    assert os.stat(tidy.tidied_path(lay)).st_mtime == when, "a day hasn't passed, so no second tidy-up ran"
