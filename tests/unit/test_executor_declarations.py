"""`executor(...)`, `@runs_on` and `@interactive`: what a Zestfile may declare and what lowering keeps."""

import sys
import textwrap

import pytest

from zest.core import ir
from zest.core.errors import UsageError
from zest.frontend import importhook, loader, lower
from zest.frontend.callbacks import Callbacks


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    saved = list(sys.path)
    yield root
    sys.path[:] = saved
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def load(project, source):
    path = project / "Zestfile.py"
    path.write_text(textwrap.dedent(source))
    loaded = loader.load(str(project), str(path))
    return loaded, lower.lower(loaded, Callbacks(str(project)), str(project))


def test_a_template_executor_is_recorded_with_its_limits(project):
    loaded, _ = load(
        project,
        """
        from zest import executor

        executor("farm", submit="farm-submit --cpus {cpus} -- {command}", interactive="farm-submit -i {command}",
                 max_jobs=500, cpus=64, mem_gb=256)
        """,
    )
    decl = loaded.executors["farm"]
    assert decl.submit == "farm-submit --cpus {cpus} -- {command}"
    assert decl.interactive == "farm-submit -i {command}"
    assert decl.max_jobs == 500
    assert decl.resources == (("cpus", 64), ("mem_gb", 256))
    assert decl.has_interactive and decl.farm is None


def test_a_python_executor_is_recorded_with_its_object(project):
    loaded, _ = load(
        project,
        """
        from zest import executor

        class Farm:
            def submit(self, command, resources): ...

        executor("py", Farm(), max_jobs=3)
        """,
    )
    decl = loaded.executors["py"]
    assert decl.submit is None and decl.max_jobs == 3 and not decl.has_interactive
    assert type(decl.farm).__name__ == "Farm"


def test_a_python_executor_with_submit_interactive_can_run_interactive_tasks(project):
    loaded, _ = load(
        project,
        """
        from zest import executor

        class Farm:
            def submit(self, command, resources): ...
            def submit_interactive(self, command, resources): ...

        executor("py", Farm())
        """,
    )
    assert loaded.executors["py"].has_interactive


@pytest.mark.parametrize(
    ("call", "message"),
    [
        ('executor("farm")', "a command template .* or a Python object"),
        ('executor("farm", object(), submit="x")', "not both or neither"),
        ('executor("farm", object())', "needs a `submit"),
        ('executor("farm", submit="x", max_jobs=0)', "at least 1"),
        ('executor("farm", submit="x", max_jobs="2")', "whole number"),
        ('executor("farm", submit="x", mem_gb=-1)', "at least 0"),
        ('executor("farm", submit="x", mem_gb=1.5)', "whole number"),
        ('executor("local", submit="x")', "can't be declared"),
    ],
)
def test_a_bad_declaration_is_refused_with_what_to_change(project, call, message):
    # The loader reports an exception that a Zestfile raises as a `UsageError` that shows its type and message.
    with pytest.raises(UsageError, match=message):
        load(project, f"from zest import executor\n{call}\n")


@pytest.mark.parametrize(
    ("call", "message"),
    [
        ('executor("all", submit="x {command}")', "`all` stands for every executor"),
        ('executor("", submit="x {command}")', "isn't empty"),
        ("executor(3, submit='x {command}')", "isn't empty, not 3"),
        ('executor("a,b", submit="x {command}")', "comma or whitespace"),
        ('executor("a b", submit="x {command}")', "comma or whitespace"),
        ('executor("a\\tb", submit="x {command}")', "comma or whitespace"),
    ],
)
def test_a_name_that_on_cant_select_is_refused(project, call, message):
    with pytest.raises(UsageError, match=message):
        load(project, f"from zest import executor\n{call}\n")


@pytest.mark.parametrize(
    "call",
    [
        'executor("farm", submit="farm-submit --cpus {cpus}")',
        'executor("farm", submit="farm-submit {command}", interactive="farm-submit -i")',
        'executor("farm", submit="farm-submit {{command}}")',
    ],
    ids=["submit", "interactive", "escaped braces"],
)
def test_a_template_without_the_command_placeholder_is_refused(project, call):
    with pytest.raises(UsageError, match=r"has no `\{command\}`"):
        load(project, f"from zest import executor\n{call}\n")


def test_a_template_with_unbalanced_braces_is_refused_when_declared(project):
    with pytest.raises(UsageError, match="isn't valid"):
        load(project, 'from zest import executor\nexecutor("farm", submit="x {command")\n')


def test_an_interactive_template_isnt_allowed_for_a_python_executor(project):
    with pytest.raises(UsageError, match="submit_interactive"):
        load(
            project,
            """
            from zest import executor

            class Farm:
                def submit(self, command, resources): ...

            executor("py", Farm(), interactive="x")
            """,
        )


def test_runs_on_is_lowered_with_the_required_flag(project):
    _, lowered = load(
        project,
        """
        from zest import runs_on

        @runs_on("farm", "local")
        def some(): pass

        @runs_on("farm", required=True)
        def only(): pass

        def plain(): pass
        """,
    )
    some, only, plain = (lowered.public[n] for n in ("some", "only", "plain"))
    assert some.runs_on == ("farm", "local") and not some.flags & ir.Flag.REQUIRED
    assert only.runs_on == ("farm",) and only.flags & ir.Flag.REQUIRED
    assert plain.runs_on == ()


def test_an_alias_keeps_the_executors_of_its_task(project):
    _, lowered = load(
        project,
        """
        from zest import runs_on

        @runs_on("farm")
        def synth(width: int = 8): pass

        small = synth.bind(width=4)
        """,
    )
    assert lowered.public["small"].runs_on == ("farm",)


def test_runs_on_without_a_name_is_refused(project):
    with pytest.raises(UsageError, match="takes the names of executors"):
        load(project, "from zest import runs_on\n@runs_on()\ndef t(): pass\n")


def test_runs_on_a_source_is_refused(project):
    with pytest.raises(UsageError, match="a source, which can't have `@runs_on`"):
        load(
            project,
            """
            from zest import runs_on, source

            @source
            @runs_on("farm")
            def info():
                return 1
            """,
        )


def test_interactive_sets_the_flag(project):
    _, lowered = load(project, "from zest import interactive\n@interactive\ndef ui(): pass\n")
    assert lowered.public["ui"].flags & ir.Flag.INTERACTIVE


def test_the_names_are_in_the_public_api():
    import zest

    assert {"executor", "runs_on", "interactive"} <= set(zest.__all__)
