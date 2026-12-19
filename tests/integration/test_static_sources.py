"""The errors and edge cases of a static source, as a user sees them."""

import os

import pytest


def fan_in(project, call):
    project.zestfile(f"""
        from zest import needs, source
        from zest_testing import record

        configs = {call}

        def use(files=needs(configs)):
            record("use", files=[p.name for p in files])
    """)


class TestFailuresAtEvaluation:
    # ASSUMPTION: the error wordings and the exit 1 without a traceback are those in the wiki Details page, Sources.

    def test_a_missing_name_fails_with_a_close_suggestion_and_no_traceback(self, project):
        project.write("config.toml")
        fan_in(project, 'source("confg.toml")')
        r = project.zest("use")
        assert r.code == 1, r
        assert "`confg.toml` doesn't exist" in r.output and "Did you mean `config.toml`?" in r.output
        assert "Traceback" not in r.output
        assert project.count("use") == 0

    def test_a_glob_that_matches_nothing_fails_naming_the_pattern(self, project):
        project.write("a.sv")
        fan_in(project, 'source("*.sv", "gen/*.sv")')
        r = project.zest("use")
        assert r.code == 1, r
        assert "`gen/*.sv` matches no file" in r.output and "allow_empty=True" in r.output

    def test_allow_empty_accepts_a_glob_that_matches_nothing(self, project):
        project.write("a.sv")
        fan_in(project, 'source("*.sv", "gen/*.sv", allow_empty=True)')
        r = project.zest("use")
        assert r.ok, r
        assert project.events("use")[0]["files"] == ["a.sv"]

    def test_a_directory_is_not_a_file(self, project):
        project.write("rtl/a.sv")
        fan_in(project, 'source("rtl")')
        r = project.zest("use")
        assert r.code == 1 and "is a directory" in r.output, r

    def test_a_path_argument_with_a_star_says_it_is_literal(self, project):
        project.zestfile("""
            from pathlib import Path
            from zest import needs, source

            configs = source(Path("*.toml"))

            def use(files=needs(configs)): pass
        """)
        r = project.zest("use")
        assert r.code == 1 and "Path arguments are literal; pass a str to use wildcards" in r.output, r

    def test_the_name_has_to_have_the_case_it_has_on_disk(self, project):
        project.write("Config.toml")
        fan_in(project, 'source("config.toml")')
        r = project.zest("use")
        assert r.code == 1 and "Did you mean `Config.toml`?" in r.output, r

    def test_listing_doesnt_evaluate_a_static_source(self, project):
        fan_in(project, 'source("missing.toml")')
        assert project.zest("--list", "--all").ok


class TestPatternShape:
    # ASSUMPTION: a pattern with `**` inside a name is an error when the Zestfile is loaded, with exit 2.
    def test_a_wildcard_pattern_shape_error_stops_at_loading(self, project):
        fan_in(project, 'source("rtl/**.sv")')
        r = project.zest("use")
        assert r.code == 2, r
        assert "`**` has to be a whole path component" in r.output


class TestWhatIsListed:
    def test_arguments_come_in_turn_and_a_file_is_listed_once(self, project):
        for name in ("z.toml", "a.toml", "c.cfg"):
            project.write(name)
        fan_in(project, 'source("z.toml", "*.toml", "c.cfg")')
        assert project.zest("use").ok
        assert project.events("use")[0]["files"] == ["z.toml", "a.toml", "c.cfg"]

    @pytest.mark.parametrize("call", ['source("**/*.sv")', 'source("rtl/**/*.sv")'])
    def test_double_star_skips_dot_and_output_directories(self, project, call):
        for name in ("rtl/a.sv", "rtl/.git/b.sv", "rtl/zest-out/c.sv", "rtl/sub/d.sv"):
            project.write(name)
        fan_in(project, call)
        assert project.zest("use").ok
        assert project.events("use")[0]["files"] == ["a.sv", "d.sv"]


class TestWhereASourceRuns:
    def test_a_source_a_plugin_owns_runs_in_the_project_root(self, project):
        project.write("pyproject.toml")
        project.write("root.toml")
        project.write("sub/sub.toml")
        project.write(
            "vendor/zest_demo_found.py",
            """
            from zest import source

            found = source("*.toml")
            """,
        )
        project.zestfile(
            """
            from zest import needs
            from zest_demo_found import found
            from zest_testing import record

            def use(files=needs(found)):
                record("use", files=[p.name for p in files])
            """,
            dir="sub",
        )
        env = {"PYTHONPATH": f"{project.path('vendor')}{os.pathsep}{project.env['PYTHONPATH']}"}
        r = project.zest("use", cwd="sub", env=env)
        assert r.ok, r
        assert project.events("use")[0]["files"] == ["pyproject.toml", "root.toml"]
