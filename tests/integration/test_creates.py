"""Integration tests for docs/Zestfiles.md, section `## @creates`.

Each test or class docstring quotes the sentence(s) of the guide that it checks. The rule that
restoring never overwrites an edited `@creates` file is tested in test_outputs.py, with the other
rules for outputs.
"""

# The guide's example, with the generator replaced by `fake-tool`. `sh` runs commands relative to
# the Zestfile's directory, so the tool writes to the declared path.
REGS_ZESTFILE = """
    from pathlib import Path
    from zest import creates, sh
    from zest_testing import record

    @creates("src/generated/{block}_regs.svh")
    def regs(block: str, spec: Path = Path("spec/regs.yaml")):
        \"\"\"Generate a register header.\"\"\"
        record("regs", block=block)
        text = f"// {block} registers from {spec.read_text().strip()}"
        sh(t"fake-tool write src/generated/{block}_regs.svh {text}")
"""


class TestCreates:
    """ "Use `@creates` for the few outputs that have to live at a fixed place in the source tree, such
    as generated files that other tools look for. The path can use the task's parameters:
    @creates("src/generated/{block}_regs.svh")" """

    def _setup(self, project):
        project.zestfile(REGS_ZESTFILE)
        project.write("spec/regs.yaml", "v1\n")

    def test_file_lives_at_the_fixed_place(self, project):
        self._setup(project)
        r = project.zest("regs", "block=uart")
        assert r.ok, r
        assert project.count("regs") == 1
        assert project.read("src/generated/uart_regs.svh") == "// uart registers from v1"

    def test_fixed_place_is_relative_to_the_zestfile(self, project):
        """ "a fixed place in the source tree" - wherever `zest` is run from."""
        self._setup(project)
        project.path("docs").mkdir()
        r = project.zest("regs", "block=uart", cwd="docs")
        assert r.ok, r
        assert project.read("src/generated/uart_regs.svh") == "// uart registers from v1"
        assert not project.path("docs/src").exists()

    def test_path_uses_the_task_parameters(self, project):
        """ "The path can use the task's parameters" """
        self._setup(project)
        assert project.zest("regs", "block=uart").ok
        assert project.zest("regs", "block=spi").ok
        assert project.read("src/generated/uart_regs.svh") == "// uart registers from v1"
        assert project.read("src/generated/spi_regs.svh") == "// spi registers from v1"
        assert [e["block"] for e in project.events("regs")] == ["uart", "spi"]

    def test_is_cached(self, project):
        """From Caching: "A task that produces files is cached. That means it takes `out`, or uses
        `@creates` or `@modifies`." """
        self._setup(project)
        assert project.zest("regs", "block=uart").ok
        r = project.zest("regs", "block=uart")
        assert r.ok, r
        assert project.count("regs") == 1
        assert project.read("src/generated/uart_regs.svh") == "// uart registers from v1"

    def test_deleted_file_is_restored(self, project):
        """The created file is an output, restored like any other: "Zest only overwrites a file if it
        is missing or if its current content was written by Zest." """
        self._setup(project)
        assert project.zest("regs", "block=uart").ok
        project.path("src/generated/uart_regs.svh").unlink()
        r = project.zest("regs", "block=uart")
        assert r.ok, r
        assert project.count("regs") == 1
        assert project.read("src/generated/uart_regs.svh") == "// uart registers from v1"

    def test_each_parameterisation_cached_separately(self, project):
        """ "The path can use the task's parameters" - so each value has its own file and cache entry."""
        self._setup(project)
        assert project.zest("regs", "block=uart").ok
        assert project.zest("regs", "block=spi").ok
        r = project.zest("regs", "block=uart")
        assert r.ok, r
        assert project.count("regs") == 2

    def test_spec_path_is_an_input(self, project):
        """The example's "spec: Path = Path("spec/regs.yaml")" - from Caching, "The content of any
        `Path` it receives" makes the task rerun."""
        self._setup(project)
        assert project.zest("regs", "block=uart").ok
        project.write("spec/regs.yaml", "v2\n")
        r = project.zest("regs", "block=uart")
        assert r.ok, r
        assert project.count("regs") == 2
        assert project.read("src/generated/uart_regs.svh") == "// uart registers from v2"

    def test_file_is_in_place_when_dependants_run(self, project):
        """ "such as generated files that other tools look for" - the file is at its fixed place when a
        dependant runs, whether the task ran or was restored."""
        zestfile = REGS_ZESTFILE.replace("from zest import creates, sh", "from zest import creates, needs, sh")
        project.zestfile(
            zestfile
            + """
    _HERE = Path(__file__).parent

    @needs(regs)
    def compile():
        header = _HERE / "src/generated/uart_regs.svh"
        record("compile", text=header.read_text() if header.exists() else None)
"""
        )
        project.write("spec/regs.yaml", "v1\n")
        assert project.zest("compile", "block=uart").ok
        project.path("src/generated/uart_regs.svh").unlink()
        r = project.zest("compile", "block=uart")
        assert r.ok, r
        assert project.count("regs") == 1
        assert [e["text"] for e in project.events("compile")] == ["// uart registers from v1"] * 2


def test_unmodified_creates_file_restore_needs_no_force(project):
    """ "Zest only replaces or removes an existing file if it has a copy of the file's current content,
    because Zest wrote it" - a restore over a file Zest wrote is silent."""
    project.zestfile(REGS_ZESTFILE)
    project.write("spec/regs.yaml", "v1\n")
    assert project.zest("regs", "block=uart").ok
    project.write("spec/regs.yaml", "v2\n")
    assert project.zest("regs", "block=uart").ok
    project.write("spec/regs.yaml", "v1\n")
    r = project.zest("regs", "block=uart")
    assert r.ok, r
    assert project.count("regs") == 2
    assert project.read("src/generated/uart_regs.svh") == "// uart registers from v1"
