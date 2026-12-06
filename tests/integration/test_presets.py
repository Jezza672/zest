"""Presets and personal defaults.

Covers docs/Zestfiles.md "## Presets and personal defaults": `presets(...)`, `--preset`,
`zest.local.toml`, the order in which values are taken, and `--help` showing where each value
came from.
"""

import re

# An uncached task (it has no `out`), so every invocation runs it and records what it received.
SYNTH = """
    from zest import needs, presets, Unkeyed
    from zest_testing import record

    presets(
        small=dict(width=8, depth=4),
        large=dict(width=64, depth=32),
    )

    def synth(width: int = 32, depth: int = 16, jobs: Unkeyed[int] = 1, seed: int = 7):
        \"\"\"Synthesise the design.\"\"\"
        record("synth", width=width, depth=depth, jobs=jobs, seed=seed)

    def report(s=needs(synth)):
        record("report")
"""


def _synth(project, *args: str, cwd=None) -> dict:
    """Run `zest synth ARGS...`, check it succeeded, and return what `synth` received."""
    r = project.zest("synth", *args, cwd=cwd)
    assert r.ok, r
    [event] = project.events("synth")
    return event


def _param_line(output: str, name: str) -> str:
    """The line of `--help` output that describes the parameter `name`."""
    for line in output.splitlines():
        if re.match(rf"\s*{re.escape(name)}\b", line):
            return line
    raise AssertionError(f"no line for parameter {name!r} in:\n{output}")


class TestPresets:
    """ "A project with many parameters can define presets" and
    "$ zest synth --preset small width=16   # values on the command line win" """

    def test_preset_sets_its_values(self, project):
        project.zestfile(SYNTH)
        event = _synth(project, "--preset", "small")
        assert (event["width"], event["depth"]) == (8, 4)

    def test_each_preset_has_its_own_values(self, project):
        project.zestfile(SYNTH)
        event = _synth(project, "--preset", "large")
        assert (event["width"], event["depth"]) == (64, 32)

    def test_without_a_preset_the_code_defaults_apply(self, project):
        project.zestfile(SYNTH)
        event = _synth(project)
        assert (event["width"], event["depth"]) == (32, 16)

    def test_values_on_the_command_line_win(self, project):
        project.zestfile(SYNTH)
        event = _synth(project, "--preset", "small", "width=16")
        assert (event["width"], event["depth"]) == (16, 4)

    def test_preset_values_reach_dependencies(self, project):
        # ASSUMPTION: a preset's values join the invocation's one set of values, like values
        # given on the command line, so they reach dependencies too.
        project.zestfile(SYNTH)
        r = project.zest("report", "--preset", "small")
        assert r.ok, r
        [event] = project.events("synth")
        assert (event["width"], event["depth"]) == (8, 4)
        assert project.count("report") == 1


class TestLocalToml:
    """ "Personal defaults go in a `zest.local.toml` next to the Zestfile." """

    def test_sets_a_value(self, project):
        """`jobs = 16`"""
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "jobs = 16\n")
        assert _synth(project)["jobs"] == 16

    def test_sets_a_string_value(self, project):
        project.zestfile("""
            from zest_testing import record

            def lint(top: str = "soc"):
                record("lint", top=top)
        """)
        project.write("zest.local.toml", 'top = "alu"\n')
        r = project.zest("lint")
        assert r.ok, r
        assert project.events("lint")[0]["top"] == "alu"

    def test_can_also_hold_settings_apart_from_the_defaults(self, project):
        """ "It can also hold your own Zest settings." and "`zest.local.toml` takes the same `[tool.zest]`
        table. That keeps settings apart from the parameter defaults at the top level of the file." """
        project.zestfile(SYNTH)
        project.write("zest.local.toml", 'jobs = 16\n\n[tool.zest]\ncache-size = "50GB"\ncpus = 2\n')
        r = project.zest("synth")
        assert r.ok, r
        [event] = project.events("synth")
        assert event["jobs"] == 16
        # The settings aren't taken for parameters, and aren't reported as unknown ones.
        assert "cache" not in r.err.lower(), r
        assert "warning" not in r.err.lower(), r

    def test_a_setting_in_the_table_is_not_a_parameter_default(self, project):
        """ "keeps settings apart from the parameter defaults at the top level of the file\" - a parameter
        called like a setting key isn't set by the `[tool.zest]` table."""
        project.zestfile("""
            from zest_testing import record

            def lint(cpus: int = 1):
                record("lint", cpus=cpus)
        """)
        project.write("zest.local.toml", "[tool.zest]\ncpus = 3\n")
        r = project.zest("lint")
        assert r.ok, r
        assert project.events("lint")[0]["cpus"] == 1

    def test_a_file_that_isnt_next_to_the_zestfile_is_ignored(self, project):
        """ "Personal defaults go in a `zest.local.toml` next to the Zestfile." """
        # ASSUMPTION: only the file in the Zestfile's own directory is read, not one in a parent
        # directory or in the directory zest was started from.
        project.zestfile(SYNTH, dir="proj")
        project.write("zest.local.toml", "jobs = 16\n")
        project.write("proj/sub/zest.local.toml", "jobs = 32\n")
        event = _synth(project, cwd="proj/sub")
        assert event["jobs"] == 1  # the code default

    def test_applies_when_zest_is_run_from_a_subdirectory(self, project):
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "jobs = 16\n")
        project.path("rtl").mkdir()
        assert _synth(project, cwd="rtl")["jobs"] == 16


class TestPrecedence:
    """ "Zest takes each value from the first of these that sets it: the command line, the preset,
    `zest.local.toml`, then the default in the code." """

    def test_the_default_in_the_code(self, project):
        project.zestfile(SYNTH)
        assert _synth(project)["width"] == 32

    def test_local_toml_beats_the_code_default(self, project):
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "width = 24\n")
        assert _synth(project)["width"] == 24

    def test_preset_beats_local_toml(self, project):
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "width = 24\n")
        assert _synth(project, "--preset", "small")["width"] == 8

    def test_command_line_beats_the_preset(self, project):
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "width = 24\n")
        assert _synth(project, "--preset", "small", "width=16")["width"] == 16

    def test_a_preset_that_doesnt_set_a_value_falls_through_to_local_toml(self, project):
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "jobs = 16\n")
        assert _synth(project, "--preset", "small")["jobs"] == 16

    def test_each_value_is_taken_separately(self, project):
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "width = 24\ndepth = 2\njobs = 16\n")
        event = _synth(project, "--preset", "small", "width=16")
        assert event["width"] == 16  # command line
        assert event["depth"] == 4  # preset
        assert event["jobs"] == 16  # zest.local.toml
        assert event["seed"] == 7  # default in the code


class TestHelpShowsWhereEachValueCameFrom:
    """ "`--help` shows where each value came from." """

    # ASSUMPTION: each parameter's line names its source: the command line (e.g. "command line"
    # or "cli"), the preset ("preset"), the file ("zest.local.toml" or "local"), or the code
    # default.
    CLI = re.compile(r"command[- ]line|\bcli\b", re.IGNORECASE)
    PRESET = re.compile(r"preset", re.IGNORECASE)
    LOCAL = re.compile(r"zest\.local\.toml|\blocal\b", re.IGNORECASE)

    def _help(self, project) -> str:
        project.zestfile(SYNTH)
        project.write("zest.local.toml", "jobs = 16\n")
        r = project.zest("synth", "--preset", "small", "width=16", "--help")
        assert r.ok, r
        assert project.count("synth") == 0
        return r.output

    def test_from_the_command_line(self, project):
        line = _param_line(self._help(project), "width")
        assert self.CLI.search(line), line
        assert "16" in line

    def test_from_the_preset(self, project):
        line = _param_line(self._help(project), "depth")
        assert self.PRESET.search(line), line
        assert "4" in line

    def test_from_local_toml(self, project):
        line = _param_line(self._help(project), "jobs")
        assert self.LOCAL.search(line), line
        assert "16" in line

    def test_from_the_code_default(self, project):
        line = _param_line(self._help(project), "seed")
        assert "default" in line.lower(), line
        assert "7" in line
        assert not (self.CLI.search(line) or self.PRESET.search(line) or self.LOCAL.search(line)), line
