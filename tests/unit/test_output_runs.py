"""Outputs and write checks as the invoker and the worker apply them: the run's manifests, what a run does to
`out`, and the checks that stop an invocation before anything runs."""

import os
import pickle
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from zest.core import ir, locations
from zest.core.check import check_access
from zest.core.encoding import encode
from zest.core.expand import Expander
from zest.core.ir import Each, Link, Outputs, ParamSlot, TaskSpec
from zest.exec import protocol
from zest.exec.runtime import Runtime, _unmatched_local, _unmatched_local_warning
from zest.frontend import declarations, importhook
from zest.frontend.settings import Settings
from zest.session.events import RunEvents
from zest.session.graphing import run_paths
from zest.session.loading import Project, Zestfiles
from zest.state import entries, layout, manifests

ZEST = str(Path(sys.executable).with_name("zest"))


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
    importhook._State.executed.clear()


def zest(project, *args, env=None):
    return subprocess.run(
        [ZEST, *args],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=None if env is None else {**os.environ, **env},
    )


def write_zestfile(project, source):
    (project / "Zestfile.py").write_text(textwrap.dedent(source))


def run_in_worker(project, source, name="t", **fields):
    """Run one work item through a `Runtime` in this process, as a worker would."""
    path = project / "Zestfile.py"
    path.write_text(textwrap.dedent(source))
    importhook.install(str(project))
    digest = importhook.register(str(path)).digest
    lay = layout.Layout(str(project))
    layout.store_snapshot(lay, digest, path.read_bytes())
    module = importhook.module_name(str(project), str(path))
    item = protocol.WorkItem(
        invocation="i",
        run="r1",
        task=protocol.TaskRef(
            f"{path}:{name}", ir.Locator(str(path), module, name), (protocol.Snapshot(module, str(path), digest),)
        ),
        log=str(project / "log"),
        **fields,
    )
    return Runtime(str(project)).run(item), lay


# the manifests of a run ----------------------------------------------------------------------------------


def test_the_manifest_is_being_written_while_the_task_runs_and_lists_the_files_afterwards(project):
    out = project / "out"
    seen = project / "seen"
    source = f"""
        import os
        from zest.state import entries, layout, manifests

        def t(*, out):
            m = manifests.read(layout.Layout({str(project)!r}), str(out))
            open({str(seen)!r}, "w").write(m.state + " " + m.run)
            (out / "a.txt").write_text("a")
    """
    keyed = ((str(out), (("seed", "int", "3"),)),)
    envelope, lay = run_in_worker(project, source, outs=(("out", str(out)),), keyed=keyed)
    assert envelope.status == protocol.Status.OK, envelope.error
    assert seen.read_text() == "being-written r1"
    done = manifests.read(lay, str(out))
    assert done is not None and done.state == manifests.ManifestState.WRITTEN and done.run == "r1"
    assert "a.txt" in done.files
    assert done.values == (("seed", "int", "3"),)


def test_each_run_gives_the_manifest_a_new_identity(project):
    out = project / "out"
    source = "def t(*, out):\n    (out / 'a').write_text('a')\n"
    _, lay = run_in_worker(project, source, outs=(("out", str(out)),))
    first = manifests.read(lay, str(out))
    run_in_worker(project, source, outs=(("out", str(out)),))
    second = manifests.read(lay, str(out))
    assert first is not None and second is not None and first.identity != second.identity


def test_a_manifest_of_another_format_counts_as_missing(project):
    import json

    lay = layout.Layout(str(project))
    out = str(project / "out")
    os.makedirs(out)
    manifests.finish(lay, out, "r", "z:t")
    path = manifests.path_of(lay, out)
    raw = json.loads(Path(path).read_text())
    assert raw["format"] == manifests.FORMAT
    raw["format"] = manifests.FORMAT + 1
    Path(path).write_text(json.dumps(raw))
    assert manifests.read(lay, out) is None


def test_a_failed_run_does_not_claim_a_file_the_user_wrote_at_a_creates_path(project):
    mine = project / "gen" / "x.h"
    mine.parent.mkdir()
    mine.write_text("mine")
    envelope, lay = run_in_worker(
        project, "def t():\n    raise RuntimeError('no')\n", creates=(("gen/x.h", str(mine)),)
    )
    assert envelope.status == protocol.Status.FAILED
    found = manifests.read(lay, str(mine))
    assert found is not None and found.files == {}


def test_a_failed_run_lists_the_creates_path_it_did_write(project):
    made = project / "gen" / "x.h"
    source = f"def t():\n    import pathlib\n    pathlib.Path({str(made.parent)!r}).mkdir(exist_ok=True)\n    pathlib.Path({str(made)!r}).write_text('z')\n    raise RuntimeError('no')\n"
    envelope, lay = run_in_worker(project, source, creates=(("gen/x.h", str(made)),))
    assert envelope.status == protocol.Status.FAILED
    found = manifests.read(lay, str(made))
    assert found is not None and list(found.files) == [""]


def test_a_failed_run_keeps_the_creates_file_an_earlier_run_wrote_and_left_alone(project):
    made = project / "gen" / "x.h"
    made.parent.mkdir()
    made.write_text("ours")
    lay = layout.Layout(str(project))
    manifests.finish(lay, str(made), "earlier", "z:t")
    envelope, _ = run_in_worker(project, "def t():\n    raise RuntimeError('no')\n", creates=(("gen/x.h", str(made)),))
    assert envelope.status == protocol.Status.FAILED
    found = manifests.read(lay, str(made))
    assert found is not None and list(found.files) == [""]


def test_emptying_that_fails_partway_leaves_the_manifest_being_written_and_the_users_files_unclaimed(
    project, monkeypatch
):
    out = project / "out"
    out.mkdir()
    (out / "theirs.txt").write_text("keep")
    lay = layout.Layout(str(project))

    def broken(*_):
        raise OSError("read-only directory")

    monkeypatch.setattr("zest.state.restore.shutil.move", broken)
    envelope, _ = run_in_worker(project, "def t(*, out):\n    pass\n", outs=(("out", str(out)),))
    assert envelope.status == protocol.Status.FAILED
    found = manifests.read(lay, str(out))
    assert found is not None and found.state == manifests.ManifestState.BEING_WRITTEN
    assert (out / "theirs.txt").read_text() == "keep"


def test_a_missing_creates_path_is_a_failure_that_names_the_task_and_the_path(project):
    path = project / "gen" / "x.h"
    envelope, _ = run_in_worker(project, "def t():\n    pass\n", creates=(("gen/x.h", str(path)),))
    assert envelope.status == protocol.Status.FAILED and envelope.error is not None
    assert "`t`" in envelope.error.message and str(path) in envelope.error.message


def test_scratch_directories_go_where_the_work_item_says(project):
    parent = project / "scratch-here"
    source = "def t(tmp):\n    return str(tmp)\n"
    envelope, _ = run_in_worker(project, source, scratch=("tmp",), scratch_dir=str(parent))
    assert envelope.status == protocol.Status.OK and envelope.value is not None
    assert pickle.loads(envelope.value).startswith(str(parent))


# whole invocations ---------------------------------------------------------------------------------------

OUT_TASK = """
    from pathlib import Path
    from zest import Out

    def build(*, out: Out):
        print("saw", sorted(p.name for p in out.iterdir()))
        (out / "mine.txt").write_text("made")
"""


def test_a_second_run_empties_out_deletes_its_own_files_and_rescues_foreign_ones(project):
    write_zestfile(project, OUT_TASK)
    first = zest(project, "build")
    assert first.returncode == 0, first.stderr
    (out,) = (project / "zest-out" / "build").iterdir()
    (out / "foreign.txt").write_text("not zest's")
    second = zest(project, "build", "--rerun")
    assert second.returncode == 0, second.stderr
    assert "saw []" in second.stdout
    rescued = [p for p in (project / ".zest" / "rescued").rglob("*") if p.is_file()]
    assert [p.name for p in rescued] == ["foreign.txt"] and rescued[0].read_text() == "not zest's"
    assert "warning:" in second.stderr and "foreign.txt" in second.stderr and ".zest/rescued" in second.stderr


def test_a_run_fails_when_a_creates_path_doesnt_exist_afterwards_and_dependants_dont_run(project):
    write_zestfile(
        project,
        """
        from zest import creates, needs

        @creates("gen/regs.h")
        def gen():
            pass

        def use(g=needs(gen)):
            print("use ran")
    """,
    )
    r = zest(project, "use")
    assert r.returncode == 1
    assert "gen" in r.stderr and "gen/regs.h" in r.stderr and "use ran" not in r.stdout


WRITER_READER = """
    from pathlib import Path
    from zest import creates, each, needs, source

    @creates("gen/regs.h")
    def writer():
        Path("gen").mkdir(exist_ok=True)
        Path("gen/regs.h").write_text("h")
"""


def test_a_static_source_covering_a_creates_path_stops_the_invocation_before_anything_runs(project):
    write_zestfile(
        project,
        WRITER_READER
        + """
    def reader(files=needs(source("gen/*.h", allow_empty=True))):
        print("reader ran")
    """,
    )
    r = zest(project, "reader", "writer")
    assert r.returncode == 2, r.stderr
    assert "gen/regs.h" in r.stderr and "@source" in r.stderr
    assert "needs(writer)" in r.stderr
    assert not (project / "gen").exists() and "reader ran" not in r.stdout


def test_a_double_star_source_doesnt_conflict_with_the_template_directory_of_a_task_in_its_zestfile(project):
    (project / "rtl").mkdir()
    (project / "rtl" / "a.sv").write_text("")
    (project / "build" / "a").mkdir(parents=True)
    (project / "build" / "a" / "old.sv").write_text("")
    write_zestfile(
        project,
        """
        from zest import Out, needs, source

        def gen(x: str = "a", *, out: Out = "build/{x}/"):
            (out / "gen.sv").write_text("")

        def lint(files=needs(source("**/*.sv"))):
            print("lint", [p.name for p in files])
        """,
    )
    r = zest(project, "lint", "gen")
    assert r.returncode == 0, r.stderr
    assert "lint ['a.sv']" in r.stdout
    assert "old.sv" not in r.stdout


def test_a_double_star_source_still_conflicts_with_a_created_file_under_it(project):
    write_zestfile(
        project,
        """
        from pathlib import Path
        from zest import Out, creates, needs, source

        def gen(x: str = "a", *, out: Out = "build/{x}/"):
            pass

        @creates("src/generated/x.svh")
        def regs():
            pass

        def lint(files=needs(source("**/*.svh", allow_empty=True))):
            pass
        """,
    )
    r = zest(project, "lint", "regs", "gen")
    assert r.returncode == 2, r.stderr
    assert "could list `" in r.stderr and "src/generated/x.svh" in r.stderr
    assert "build/" not in r.stderr
    assert 'exclude=["src/generated/x.svh"]' in r.stderr


def test_exclude_keeps_a_source_off_a_created_file(project):
    write_zestfile(
        project,
        """
        from zest import creates, needs, source

        @creates("src/generated/x.svh")
        def regs():
            from pathlib import Path
            Path("src/generated").mkdir(parents=True, exist_ok=True)
            Path("src/generated/x.svh").write_text("")

        def lint(files=needs(source("**/*.svh", allow_empty=True, exclude=["src/generated/**"]))):
            print("lint", [p.name for p in files])
        """,
    )
    r = zest(project, "lint", "regs")
    assert r.returncode == 0, r.stderr
    assert "could list" not in r.stderr
    assert "lint []" in r.stdout


def test_exclude_keeps_a_source_off_an_output_directory_its_pattern_names(project):
    (project / "build" / "b").mkdir(parents=True)
    (project / "build" / "b" / "z.sv").write_text("")
    source = """
        from zest import Out, needs, source

        def gen(x: str = "a", *, out: Out = "build/{x}/"):
            (out / "g.sv").write_text("")

        def lint(files=needs(source("build/*/*.sv", %s))):
            print("lint", [p.name for p in files])
    """
    write_zestfile(project, source % "exclude=['build/a/**']")
    r = zest(project, "lint", "gen")
    assert r.returncode == 0, r.stderr
    assert "could list" not in r.stderr
    assert "lint ['z.sv']" in r.stdout
    write_zestfile(project, source % "allow_empty=True")
    r = zest(project, "lint", "gen")
    assert r.returncode == 2
    assert "could list files in" in r.stderr


def test_a_source_no_zestfile_owns_skips_only_zest_out_so_it_conflicts_with_a_template_directory(project):
    (project / "lib").mkdir()
    (project / "lib" / "plugin_sources.py").write_text(
        "from zest import source\nall_sv = source('**/*.sv', allow_empty=True)\n"
    )
    write_zestfile(
        project,
        """
        from plugin_sources import all_sv
        from zest import Out, needs

        def gen(x: str = "a", *, out: Out = "build/{x}/"):
            pass

        def lint(files=needs(all_sv)):
            pass
        """,
    )
    r = zest(
        project,
        "lint",
        "gen",
        env={"PYTHONPATH": os.pathsep.join(filter(None, [str(project / "lib"), os.environ.get("PYTHONPATH")]))},
    )
    assert r.returncode == 2, r.stdout + r.stderr
    assert "could list files in" in r.stderr


def test_a_worker_evaluates_a_static_source_without_the_template_directories_of_its_zestfile(project, monkeypatch):
    for name in ["build/x/g.sv", "rtl/a.sv"]:
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("")
    source = """
        from zest import Out, source

        configs = source("**/*.sv")

        def gen(x: str = "x", *, out: Out = "build/{x}/"):
            pass
    """
    monkeypatch.chdir(project)
    envelope, _ = run_in_worker(project, source, name="configs")
    assert [Path(p).relative_to(project).as_posix() for p in envelope.paths] == ["rtl/a.sv"]


def test_a_worker_evaluates_a_static_source_with_the_output_dir_its_item_carries(project, monkeypatch):
    for name in ["built/g.sv", "rtl/a.sv", "elsewhere/b.sv"]:
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("")
    # The root Zestfile's own `settings(...)` isn't what the worker uses: the invoker resolved the setting.
    source = """
        from zest import settings, source

        settings(output_dir="elsewhere")
        configs = source("**/*.sv")
    """
    monkeypatch.chdir(project)
    monkeypatch.setattr(declarations._StaticSources, "output_dir", "zest-out")  # restored after the test
    envelope, _ = run_in_worker(project, source, name="configs", output_dir="built")
    assert sorted(Path(p).relative_to(project).as_posix() for p in envelope.paths) == ["elsewhere/b.sv", "rtl/a.sv"]


def test_a_static_source_covering_a_creates_path_is_reported_before_the_source_is_evaluated(project):
    write_zestfile(
        project,
        WRITER_READER
        + """
    def reader(files=needs(source("gen/*.h"))):
        print("reader ran")
    """,
    )
    r = zest(project, "reader", "writer")
    assert r.returncode == 2, r.stderr
    assert "needs(writer)" in r.stderr
    assert "matches no file" not in r.stderr and "rerun with" not in r.stderr


def test_a_static_source_that_lists_a_file_a_fan_out_point_creates_gives_one_error(project):
    (project / "gen").mkdir()
    (project / "gen" / "regs.h").write_text("h")
    write_zestfile(
        project,
        """
        from zest import creates, each, needs, source

        files = source("gen/*.h")

        @source
        def names():
            return ["regs"]

        @creates("gen/{n}.h")
        def writer(n: str):
            pass

        def top(a=needs(writer, n=each(names)), f=needs(files)):
            print("top ran")
        """,
    )
    r = zest(project, "top")
    assert r.returncode == 2, r.stderr
    assert r.stderr.count("gen/regs.h`, which `writer") == 1, r.stderr
    assert "top ran" not in r.stdout


def test_a_dynamic_source_listing_a_written_path_fails_the_check_without_a_rerun_hint(project):
    write_zestfile(
        project,
        WRITER_READER
        + """
    @source
    def headers():
        return [Path("gen/regs.h")]

    def reader(files=needs(headers)):
        print("reader ran")
    """,
    )
    r = zest(project, "reader", "writer")
    assert r.returncode == 2, r.stderr
    assert "gen/regs.h" in r.stderr and "rerun with" not in r.stderr
    assert not (project / "gen").exists()


def test_the_access_check_runs_before_a_source_is_evaluated(project):
    write_zestfile(
        project,
        """
        from pathlib import Path
        from zest import creates, needs, source

        @source
        def noisy():
            Path("evaluated").write_text("yes")
            return []

        @creates("gen/x")
        def one(n=needs(noisy)): pass

        @creates("gen/x")
        def two(): pass
    """,
    )
    r = zest(project, "one", "two")
    assert r.returncode == 2, r.stderr
    assert "gen/x" in r.stderr
    assert not (project / "evaluated").exists()


FAN_OUT = """
    from pathlib import Path
    from zest import creates, each, needs, source

    {props}

    @creates("gen/shared.h")
    def prove(prop: str):
        print("prove ran")

    def top(r=needs(prove, prop=each(props))):
        print("top ran")
"""


PROPS_SOURCE = """@source
    def props():
        return ["a", "b"]"""

PROPS_TASK = """@creates("gen/p")
    def props():
        Path("gen").mkdir(exist_ok=True)
        Path("gen/p").write_text("p")
        return ["a", "b"]"""


@pytest.mark.parametrize("props", [PROPS_SOURCE, PROPS_TASK], ids=["source", "task"])
def test_points_of_a_fan_out_that_write_one_path_are_never_scheduled(project, props):
    write_zestfile(project, FAN_OUT.format(props=props))
    r = zest(project, "top")
    assert r.returncode in (1, 2), r.stderr
    assert "gen/shared.h" in r.stderr
    assert "prove ran" not in r.stdout and "top ran" not in r.stdout


KEEP_GOING_FAN_OUTS = """
    from pathlib import Path
    from zest import creates, each, needs

    @creates("gen/props")
    def props():
        Path("gen").mkdir(exist_ok=True)
        Path("gen/props").write_text("p")
        return ["a", "b"]

    @creates("gen/props2")
    def props2(p=needs(props)):
        Path("gen/props2").write_text("p")
        return ["a"]

    @creates("gen/shared.h")
    def clash(prop: str):
        Path("gen/clash-ran").write_text("x")

    def top(r=needs(clash, prop=each(props))):
        print("top ran")

    @creates("gen/shared.h")
    def lone(prop: str):
        Path("gen/shared.h").write_text("h")

    def later(r=needs(lone, prop=each(props2))):
        print("later ran")
"""


def test_points_a_check_rejects_leave_no_writes_behind_for_later_fan_outs(project):
    write_zestfile(project, KEEP_GOING_FAN_OUTS)
    r = zest(project, "--keep-going", "top", "later")
    assert "gen/shared.h" in r.stderr
    assert not (project / "gen" / "clash-ran").exists() and "top ran" not in r.stdout
    assert (project / "gen" / "shared.h").read_text() == "h" and "later ran" in r.stdout


# the access set of an invocation -------------------------------------------------------------------------


def _zestfiles(specs):
    files = {"/z": SimpleNamespace(directory="/proj", pools={})}
    return Zestfiles(
        Project("/proj", "/z", "/proj"),
        None,  # ty: ignore[invalid-argument-type]
        files,  # ty: ignore[invalid-argument-type]
        {"/z": {s.name: s for s in specs}},
        {},
        Settings("/proj", {}, {}),
    )


def _hashed_spec(name):
    out = ParamSlot("out", ir.Role.OUT, "", encode("zest-out/shared/{hash}"))
    return TaskSpec(
        id=ir.task_id(name), full_path=f"/z:{name}", locator=ir.Locator("/z", "m", name), kind=ir.Kind.TASK, flags=ir.Flag(0),
        name=name, params=(ParamSlot("seed", ir.Role.VALUE, "", None), out), outputs=Outputs(template="shared/{hash}"),
    )  # fmt: skip


class _Ask:
    def convert(self, task, name, raw):
        return encode(raw)

    def each(self, callback, assignment):
        return []


def _top(name, *links):
    return TaskSpec(
        id=ir.task_id(name), full_path=f"/z:{name}", locator=ir.Locator("/z", "m", name), kind=ir.Kind.TASK, flags=ir.Flag(0),
        name=name, params=tuple(ParamSlot(link.param, ir.Role.NEEDS, "", None, True, False) for link in links),
        links=links,
    )  # fmt: skip


def _paths(specs, requested, monkeypatch=None):
    table = {s.id: s for s in specs}
    graph = Expander(table, {}, _Ask())([ir.task_id(r) for r in requested])
    return graph, run_paths(_zestfiles(specs), graph, graph.order)


def test_the_same_task_with_different_values_on_one_hashed_path_is_a_hash_clash(monkeypatch):
    monkeypatch.setattr("zest.core.expand.location_hash", lambda *_: "same")
    monkeypatch.setattr("zest.core.locations.location_hash", lambda *_, **__: "same")
    sim = _hashed_spec("sim")
    link = Link("r", sim.id, each=(Each("seed", ir.EachKind.LIST, (encode(1), encode(2))),))
    graph, runs = _paths([sim, _top("top", link)], ["top"])
    assert all(w.hashed for r in runs for w in r.writes)
    errors = check_access(graph, runs)
    assert len(errors) == 1 and "hash clash" in str(errors[0])


def test_two_different_tasks_on_one_hashed_path_are_not_a_hash_clash(monkeypatch):
    monkeypatch.setattr("zest.core.expand.location_hash", lambda *_: "same")
    monkeypatch.setattr("zest.core.locations.location_hash", lambda *_, **__: "same")
    one, two = _hashed_spec("one"), _hashed_spec("two")
    links = (Link("a", one.id, fixed=(("seed", encode(1)),)), Link("b", two.id, fixed=(("seed", encode(1)),)))
    graph, runs = _paths([one, two, _top("top", *links)], ["top"])
    errors = check_access(graph, runs)
    assert len(errors) == 1 and "hash clash" not in str(errors[0]) and "`one" in str(errors[0])


def test_the_values_behind_a_location_are_those_its_template_names_and_its_hash_covers():
    names = ["seed", "config", "jobs"]
    keyed = ["seed", "config"]
    assert locations.values_behind(None, names, keyed) == ["seed", "config"]
    assert locations.values_behind("out/{seed}/{hash}", names, keyed) == ["seed", "config"]
    assert locations.values_behind("out/{seed}", names, keyed) == ["seed"]
    assert locations.values_behind("out/{jobs}", names, keyed) == ["jobs"]
    assert locations.values_behind("out", names, keyed) == []


def test_a_source_a_task_sweeps_over_is_checked_for_the_paths_it_lists(project):
    write_zestfile(
        project,
        WRITER_READER
        + """
    @source
    def headers():
        return [Path("gen/regs.h")]

    def sweeper(header: Path = each(headers)):
        print("sweeper ran")
    """,
    )
    r = zest(project, "sweeper", "writer")
    assert r.returncode == 2, r.stderr
    assert "gen/regs.h" in r.stderr
    assert "sweeper ran" not in r.stdout and not (project / "gen").exists()


def test_run_paths_reads_every_path_parameter_of_a_task_and_of_a_source(project):
    def slot(name, default, role=ir.Role.VALUE):
        return ParamSlot(name, role, "", encode(default))

    def make(name, kind, *params):
        return TaskSpec(
            id=ir.task_id(name), full_path=f"/z:{name}", locator=ir.Locator("/z", "m", name), kind=kind, flags=ir.Flag(0),
            name=name, params=params,
        )  # fmt: skip

    task = make("task", ir.Kind.TASK, slot("n", 1), slot("second", Path("/p/second.h")))
    src = make("src", ir.Kind.SOURCE, slot("data", Path("/p/data.csv")))
    plain = make("plain", ir.Kind.SOURCE, slot("n", 1))
    link_src = Link("a", src.id)
    link_plain = Link("b", plain.id)
    top = TaskSpec(
        id=ir.task_id("top"), full_path="/z:top", locator=ir.Locator("/z", "m", "top"), kind=ir.Kind.TASK, flags=ir.Flag(0),
        name="top", params=tuple(ParamSlot(n, ir.Role.NEEDS, "", None, True, False) for n in "abc"),
        links=(link_src, link_plain, Link("c", task.id)),
    )  # fmt: skip
    specs = [task, src, plain, top]
    _, runs = _paths(specs, ["top"])
    by_name = {r.name: r for r in runs}
    assert by_name["task"].reads == ("/p/second.h",)
    assert by_name["src"].reads == ("/p/data.csv",)
    assert "plain" not in by_name
    assert all(r.writes == () for r in runs if r.name in ("src", "task"))


def _location(path, *rels):
    files = [entries.OutFile("", entries.FileKind.DIR, 0o755)]
    files += [entries.OutFile(rel, entries.FileKind.FILE, 0o644, 1, b"d" * 32, None, "") for rel in rels]
    return entries.OutLocation(path, tuple(files))


def test_local_patterns_that_match_no_output_file_are_unmatched():
    outs = ["/o"]
    locations = [_location("/o", "waves/a.vcd", "report.txt")]
    assert _unmatched_local(["waves/**", "*.txt"], locations, outs) == []
    assert _unmatched_local(["wave/**", "**/*.vcd", "*.vcd", "w?ves/*.vcd"], locations, outs) == ["wave/**", "*.vcd"]
    assert _unmatched_local([], locations, outs) == []


def test_local_patterns_apply_to_out_directories_only():
    locations = [_location("/o", "a.txt"), _location("/made", "waves/a.vcd")]
    assert _unmatched_local(["waves/**"], locations, ["/o"]) == ["waves/**"]


def test_the_unmatched_local_warning_names_the_task_and_patterns():
    text = _unmatched_local_warning("sim", ["wave/**", "*.vcd"])
    assert "`sim`" in text and "`wave/**`" in text and "`*.vcd`" in text


def test_two_runs_of_a_task_give_one_unmatched_local_warning():
    from zest.state import logs

    shown = []
    console = SimpleNamespace(record=lambda run_id, record: shown.append(record))
    events = RunEvents(None, None, None, console, None, None, None, {})  # ty: ignore[invalid-argument-type]
    warning = logs.LogRecord(logs.LogKind.WARNING, 0.0, _unmatched_local_warning("sim", ["wave/**"]).encode())
    other = logs.LogRecord(logs.LogKind.WARNING, 0.0, _unmatched_local_warning("sim2", ["wave/**"]).encode())
    plain = logs.LogRecord(logs.LogKind.WARNING, 0.0, b"something else")
    for record in (warning, warning, other, plain, plain):
        events.record("run", record)
    assert shown == [warning, other, plain, plain]
