"""What the invoker sends to workers, and the command-line behaviours that depend on it."""

import pickle
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, cast

import pytest

import zest as zest_package
from zest.core import ir
from zest.core.encoding import encode, unencodable
from zest.frontend import importhook, loader, lower, values
from zest.session.invocation import Invocation, run_id


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    yield tmp_path
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def load(root, text):
    path = root / "Zestfile.py"
    path.write_text(textwrap.dedent(text))
    return loader.load(str(root), str(path))


def resolve(loaded, names, given=()):
    specs = lower.lower(loaded).public
    requests = [values.Request(specs[n], loaded, loaded.tasks[n]) for n in names]
    return values.resolve(requests, list(given), [], "/cwd")


def zest(project, *args, cwd=None):
    exe = Path(sys.executable).with_name("zest")
    return subprocess.run(
        [str(exe), *args],
        cwd=cwd or project,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def invocation():
    return Invocation(None, None)  # ty: ignore[invalid-argument-type]


def test_runs_sharing_a_value_get_the_same_pickled_bytes_pickled_once(project, monkeypatch):
    loaded = load(project, "def a(w: int = 5): pass\ndef b(w: int = 5): pass\n")
    first, second = resolve(loaded, ["a", "b"])
    calls = []
    real = pickle.dumps
    monkeypatch.setattr(
        pickle,
        "dumps",
        lambda value, *a, **k: calls.append(value) or real(value, *a, **k),
    )
    inv = invocation()
    (a_values, _), (b_values, _) = inv._payload(first), inv._payload(second)
    assert a_values[0][1] is b_values[0][1]
    assert calls == [5]


class Opaque:
    def __init__(self, n):
        self.n = n


def _resolved(value, encoded, origin=values.Origin.BOUND):
    found = values.Value("c", ir.Role.VALUE, value, encoded, None, origin, True)
    return values.Resolved(cast(Any, None), (found,), (), (), ())


def test_values_with_no_encoding_are_not_shared_through_the_cache(project):
    inv = invocation()
    stand_in = unencodable("Opaque")
    (first, _) = inv._payload(_resolved(Opaque(1), stand_in))
    (second, _) = inv._payload(_resolved(Opaque(2), stand_in))
    assert pickle.loads(first[0][1]).n == 1
    assert pickle.loads(second[0][1]).n == 2
    assert inv._pickled == {}


def test_values_that_encode_equal_but_differ_in_type_are_pickled_apart(project):
    inv = invocation()
    assert encode({1}).data == encode(frozenset({1})).data
    (first, _) = inv._payload(_resolved({1}, encode({1})))
    (second, _) = inv._payload(_resolved(frozenset({1}), encode(frozenset({1}))))
    assert type(pickle.loads(first[0][1])) is set
    assert type(pickle.loads(second[0][1])) is frozenset


def test_a_bind_alias_with_the_same_values_is_the_same_run(project):
    loaded = load(project, "def synth(width: int = 32): pass\nsmall = synth.bind(width=8)\n")
    specs = lower.lower(loaded).public
    base, alias = (
        resolve(loaded, ["synth", "small"], [])[0],
        resolve(loaded, ["small"])[0],
    )
    other = resolve(loaded, ["synth"], [("width", "8")])[0]
    assert run_id(specs["small"], alias) == run_id(specs["synth"], other)
    assert run_id(specs["synth"], base) != run_id(specs["synth"], other)


def test_run_ids_frame_names_and_values(project):
    loaded = load(
        project,
        "def t(ab: str = 'c', a: str = 'bc'): pass\ndef u(ab: str = 'cb', a: str = 'c'): pass\n",
    )
    specs = lower.lower(loaded).public
    t, u = resolve(loaded, ["t", "u"])
    assert run_id(specs["t"], t) != run_id(specs["u"], u)


UNPICKLABLE = """
    import threading
    from pathlib import Path
    from zest import parameter

    class Holder:
        def __init__(self, path):
            self.lock = threading.Lock()
            self.path = path

    @parameter
    def holder(p: Path = Path("d")) -> Holder:
        return Holder(p)

    def show(holder):
        print("PATH=" + str(holder.path))
"""


def test_an_unpicklable_converted_value_is_converted_again_against_the_directory_zest_ran_in(
    project,
):
    (project / "Zestfile.py").write_text(textwrap.dedent(UNPICKLABLE))
    (project / "sub").mkdir()
    done = zest(project, "show", "holder=rel/x", cwd=project / "sub")
    assert done.returncode == 0, done.stderr
    assert f"PATH={(project / 'sub' / 'rel' / 'x').resolve()}" in done.stdout.replace(
        str(project), str(project.resolve())
    )


OBJECTS = """
    class Obj:
        def __init__(self, n):
            self.n = n
        def __repr__(self):
            return f"Obj({self.n})"

    def show(cfg=None):
        print("CFG=", cfg)

    a = show.bind(cfg=Obj(1))
    b = show.bind(cfg=Obj(2))
"""


def test_binding_a_value_with_no_encoding_is_an_error(project):
    (project / "Zestfile.py").write_text(textwrap.dedent(OBJECTS))
    done = zest(project, "a", "b")
    assert done.returncode == 2
    assert "`cfg`" in done.stderr and "@parameter" in done.stderr
    assert "CFG=" not in done.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["t", "widht=1"],
        ["need", "n=1"],
        ["t", "d=1"],
        ["t", "zzz.w=1"],
        ["t", "--", "x"],
        ["need"],
        ["t", "w=abc"],
    ],
)
def test_errors_exit_2_with_an_error_line_before_anything_runs(project, args):
    (project / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            from zest import needs
            def dep(): pass
            def t(w: int = 1, d=needs(dep)):
                Path("ran").write_text("x")
            def need(n: int, m: int):
                Path("ran").write_text("x")
            """
        )
    )
    done = zest(project, *args)
    assert done.returncode == 2
    assert done.stderr.startswith("error:")
    assert not (project / "ran").exists()


CHAIN = """
    from zest import needs

    def c(depth: int = 2, width: int = 1): pass
    def d(): pass
    def b(x=needs(c), z=needs(d), width: int = 1): pass
    def a(y=needs(b), w=needs(d)): pass
"""


def test_help_shows_the_dependency_chain(project):
    (project / "Zestfile.py").write_text(textwrap.dedent(CHAIN))
    done = zest(project, "a", "--help")
    assert done.returncode == 0, done.stderr
    assert "  needs: b \u2190 c, d; d\n" in done.stdout
    rows = {line.split()[0]: line for line in done.stdout.splitlines() if "=" in line}
    assert rows["width"].rstrip().endswith("(via b, c)")
    assert rows["depth"].rstrip().endswith("(via c)")


MODES = """
    import enum
    from zest import needs, parameter

    class Mode(enum.Enum):
        debug = 1
        release = 2

    @parameter
    def tool(name: str = "x"):
        return lambda: name

    def build(mode: Mode, tool=None, width: int = 1):
        print("BUILD", mode.name, tool())

    def sim(b=needs(build, mode=Mode.release, tool="y")):
        print("SIM")
"""


def test_a_value_fixed_by_a_link_reaches_a_worker_that_converts_again(project):
    (project / "Zestfile.py").write_text(textwrap.dedent(MODES))
    done = zest(project, "sim")
    assert done.returncode == 0, done.stderr
    assert "BUILD release y" in done.stdout and "SIM" in done.stdout


def test_a_failed_dependency_suggests_rerunning_just_that_task_with_its_values(project):
    (project / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            from zest import needs
            def build(mode: str = "debug"):
                raise RuntimeError(mode)
            def sim(b=needs(build, mode="release")): pass
            """
        )
    )
    done = zest(project, "sim")
    assert done.returncode == 1
    assert "rerun with: zest build mode=release\n" in done.stderr


SHARED = """
    from zest import needs
    def build(mode: str = "debug"):
        with open("runs.txt", "a") as f:
            f.write(mode + "\\n")
    build_rel = build.bind(mode="release")
    def sim(b=needs(build, mode="release")):
        pass
"""


@pytest.mark.parametrize("args", [["build_rel", "sim"], ["build", "mode=release", "sim"]])
def test_a_dependency_shared_by_run_identity_runs_once(project, args):
    (project / "Zestfile.py").write_text(textwrap.dedent(SHARED))
    done = zest(project, *args)
    assert done.returncode == 0, done.stderr
    assert (project / "runs.txt").read_text() == "release\n"


LINKED = """
    from zest import needs
    def build(mode: str = "a", width: int = 1):
        pass
    def sim(b=needs(build, mode="x")):
        pass
"""


def test_a_parameter_fixed_by_a_link_isnt_offered_for_completion(project, monkeypatch):
    from zest.surfaces import completion

    (project / "Zestfile.py").write_text(textwrap.dedent(LINKED))
    monkeypatch.chdir(project)
    offered = [w for w, _, _ in completion.candidates(["sim", ""], str(project))]
    assert "width=" in offered and "mode=" not in offered


def test_help_and_errors_say_a_link_fixed_the_value_not_bind(project):
    (project / "Zestfile.py").write_text(textwrap.dedent(LINKED))
    helped = zest(project, "sim", "--help")
    mode = next(line for line in helped.stdout.splitlines() if line.lstrip().startswith("mode"))
    assert "fixed by the task that needs it: x" in mode and "bind" not in mode
    refused = zest(project, "sim", "mode=y")
    assert refused.returncode == 2
    assert "`needs` link" in refused.stderr and "bind" not in refused.stderr


def test_a_link_fixed_value_that_cant_be_pickled_is_a_usage_error(project):
    (project / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            import enum
            from zest import needs, parameter

            def _make():
                class Local(enum.Enum):
                    a = 1
                return Local.a

            @parameter
            def tool(name: str = "x"):
                return lambda: name

            def build(mode=None, tool=None): pass
            def sim(b=needs(build, mode=_make())): pass
            """
        )
    )
    done = zest(project, "sim")
    assert done.returncode == 2, done.stderr
    assert done.stderr.startswith("error:")
    assert "`needs` link" in done.stderr and "`build`" in done.stderr and "`mode`" in done.stderr


def test_a_failing_task_shows_no_frames_of_zest(project):
    (project / "Zestfile.py").write_text("def bad():\n    raise ValueError('boom')\n")
    done = zest(project, "bad")
    assert done.returncode == 1
    assert "ValueError: boom" in done.stderr and "Zestfile.py" in done.stderr
    assert "runtime.py" not in done.stderr and "types.py" not in done.stderr
    zest_dir = str(Path(zest_package.__file__).parent)
    files = re.findall(r'File "([^"]+)"', done.stderr)
    assert files and not [f for f in files if f.startswith(zest_dir)]


def test_a_task_called_as_a_function_leaves_no_frame_of_zest_in_the_middle(project):
    (project / "Zestfile.py").write_text("def helper():\n    raise ValueError('boom')\n\ndef boom():\n    helper()\n")
    done = zest(project, "boom")
    assert done.returncode == 1
    files = re.findall(r'File "([^"]+)"', done.stderr)
    assert len(files) == 2 and all(f.endswith("Zestfile.py") for f in files)


def test_a_value_that_cant_be_sent_is_refused_before_any_task_runs(project):
    (project / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            import enum
            from pathlib import Path
            from zest import needs

            def _make():
                class Local(enum.Enum):
                    a = 1
                return Local.a

            def build(mode=None): pass
            def ok():
                Path("ran").write_text("x")
            def bad(b=needs(build, mode=_make())): pass
            """
        )
    )
    done = zest(project, "ok", "bad")
    assert done.returncode == 2, done.stderr
    assert not (project / "ran").exists()


def test_the_rerun_hint_includes_the_values_and_arguments_given(project):
    (project / "Zestfile.py").write_text("def build(mode: str = 'debug', *args):\n    raise RuntimeError(mode)\n")
    done = zest(project, "build", "mode=release with space", "--", "-x", "a b")
    assert done.returncode == 1
    assert "rerun with: zest build 'mode=release with space' -- -x 'a b'" in done.stderr


PAIR = """
    def a():
        raise RuntimeError("a")

    def b(x: int = 1, *args):
        raise RuntimeError("b")
"""


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["a", "b", "x=2"], "rerun with: zest a\n"),
        (["b", "a", "x=2"], "rerun with: zest b x=2\n"),
        (["a", "b", "--", "z"], "rerun with: zest a\n"),
        (["b", "a", "--", "z"], "rerun with: zest b -- z\n"),
    ],
)
def test_the_rerun_hint_keeps_only_what_the_failed_task_takes(project, args, expected):
    (project / "Zestfile.py").write_text(textwrap.dedent(PAIR))
    done = zest(project, *args)
    assert done.returncode == 1, done.stderr
    assert expected in done.stderr


def test_the_rerun_hint_leaves_out_a_prefixed_value_for_another_task(project):
    (project / "Zestfile.py").write_text(
        textwrap.dedent(
            """
            def a(x: int = 1):
                raise RuntimeError("a")

            def b(x: int = 1):
                raise RuntimeError("b")
            """
        )
    )
    done = zest(project, "a", "b", "x=2", "b.x=2")
    assert done.returncode == 1, done.stderr
    assert "rerun with: zest a x=2\n" in done.stderr


LINKS = """
    from zest import needs

    def build(items: list[str] = None, cfg=None, mode: str = "debug"):
        raise RuntimeError("build")

    def listed(b=needs(build, items=["a,b"])): pass
    def mapped(b=needs(build, cfg={"k": 1})): pass
    def plain(b=needs(build, mode="release")): pass
"""


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ("listed", "rerun with: zest listed\n"),
        ("mapped", "rerun with: zest mapped\n"),
        ("plain", "rerun with: zest build mode=release\n"),
    ],
)
def test_a_linked_value_that_doesnt_read_back_reruns_the_task_that_links_it(project, task, expected):
    (project / "Zestfile.py").write_text(textwrap.dedent(LINKS))
    done = zest(project, task)
    assert done.returncode == 1, done.stderr
    assert expected in done.stderr
