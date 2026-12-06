"""docs/Zestfiles.md, "# Hiding tasks".

Task names are chosen so a name can't appear in the listing for another reason (a docstring, a
heading): each is a made-up word.

Each test or class docstring quotes the sentence(s) of the guide that it checks.
"""

import re

ZESTFILE = """
    from zest import hidden, source, needs
    from zest_testing import record

    def shown_chore():
        \"\"\"A visible task.\"\"\"
        record("shown_chore")

    def _quiet_helper():
        record("_quiet_helper")

    @hidden
    def secret_chore():
        \"\"\"A hidden task.\"\"\"
        record("secret_chore")

    @source
    def wibble_info():
        record("wibble_info")
        return "v1"

    def uses_helper(info=needs(wibble_info)):
        _quiet_helper()
        record("uses_helper", info=info)
"""


def listed(output: str, name: str) -> bool:
    return re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", output) is not None


class TestUnderscoreFunctions:
    """ "Functions whose names start with `_` are not tasks." """

    def test_not_listed(self, project):
        """ "Functions whose names start with `_` are not tasks.\""""
        project.zestfile(ZESTFILE)
        for args in ([], ["--list"], ["--list", "--all"]):
            r = project.zest(*args)
            assert r.ok, r
            assert listed(r.output, "shown_chore"), r
            assert not listed(r.output, "_quiet_helper"), (args, r)

    def test_cant_be_run(self, project):
        """ "Functions whose names start with `_` are not tasks.\""""
        project.zestfile(ZESTFILE)
        r = project.zest("_quiet_helper")
        assert not r.ok, r
        assert project.count("_quiet_helper") == 0
        # Control: the Zestfile itself loads, so the failure is about the name.
        assert project.zest("shown_chore").ok
        assert project.count("shown_chore") == 1

    def test_still_usable_as_ordinary_python_helpers(self, project):
        """ "Functions whose names start with `_` are not tasks.\" (they are helpers)"""
        project.zestfile(ZESTFILE)
        r = project.zest("uses_helper")
        assert r.ok, r
        assert project.count("_quiet_helper") == 1


class TestHiddenTasks:
    """ "Tasks marked `@hidden`, which includes all sources, can still be run but aren't shown in the
    task list. `zest --list --all` shows them too." """

    def test_hidden_task_can_still_be_run(self, project):
        """ "Tasks marked `@hidden` ... can still be run\""""
        project.zestfile(ZESTFILE)
        r = project.zest("secret_chore")
        assert r.ok, r
        assert project.count("secret_chore") == 1

    def test_hidden_task_isnt_in_the_task_list(self, project):
        """ "Tasks marked `@hidden` ... aren't shown in the task list.\""""
        project.zestfile(ZESTFILE)
        for args in ([], ["--list"]):
            r = project.zest(*args)
            assert r.ok, r
            assert listed(r.output, "shown_chore"), r
            assert not listed(r.output, "secret_chore"), (args, r)

    def test_list_all_shows_hidden_tasks(self, project):
        """ "`zest --list --all` shows them too.\""""
        project.zestfile(ZESTFILE)
        r = project.zest("--list", "--all")
        assert r.ok, r
        assert listed(r.output, "secret_chore"), r
        assert listed(r.output, "shown_chore"), r

    def test_list_all_still_leaves_out_underscore_functions(self, project):
        """ "Functions whose names start with `_` are not tasks.\" - not even with `--all`."""
        project.zestfile(ZESTFILE)
        r = project.zest("--list", "--all")
        assert r.ok, r
        assert listed(r.output, "secret_chore"), r
        assert not listed(r.output, "_quiet_helper"), r

    def test_hiding_doesnt_stop_a_task_being_a_dependency(self, project):
        """ "Tasks marked `@hidden` ... can still be run\""""
        project.zestfile("""
            from zest import hidden, needs
            from zest_testing import record

            @hidden
            def prep():
                record("prep")
                return 5

            def top(n=needs(prep)):
                record("top", n=n)
        """)
        r = project.zest("top")
        assert r.ok, r
        assert [e["n"] for e in project.events("top")] == [5]


class TestSourcesAreHidden:
    """ "Tasks marked `@hidden`, which includes all sources" """

    def test_dynamic_source_isnt_listed_but_is_listed_with_all(self, project):
        """ "Tasks marked `@hidden`, which includes all sources ... aren't shown in the task list. `zest --list --all` shows them too.\""""
        project.zestfile(ZESTFILE)
        plain = project.zest("--list")
        assert plain.ok, plain
        assert not listed(plain.output, "wibble_info"), plain
        everything = project.zest("--list", "--all")
        assert everything.ok, everything
        assert listed(everything.output, "wibble_info"), everything

    def test_dynamic_source_can_be_run(self, project):
        """ "Tasks marked `@hidden`, which includes all sources, can still be run\""""
        project.zestfile(ZESTFILE)
        r = project.zest("wibble_info")
        assert r.ok, r
        assert project.count("wibble_info") == 1

    def test_static_source_isnt_listed_but_is_listed_with_all(self, project):
        """ "which includes all sources\""""
        # ASSUMPTION: a static `source(...)` is a source too, named by the variable it is assigned to.
        project.write("config.toml", "a = 1\n")
        project.zestfile("""
            from zest import source

            def shown_chore():
                pass

            wobble_configs = source("config.toml")
        """)
        plain = project.zest("--list")
        assert plain.ok, plain
        assert not listed(plain.output, "wobble_configs"), plain
        everything = project.zest("--list", "--all")
        assert everything.ok, everything
        assert listed(everything.output, "wobble_configs"), everything

    def test_a_source_named_with_an_underscore_or_no_name_is_usable_but_neither_listed_nor_runnable(self, project):
        """ "Functions whose names start with `_` are not tasks." and sources are used in `needs(...)`"""
        # ASSUMPTION: a source bound to a `_` name, or to no name, can be needed but not listed or run by name.
        project.write("config.toml", "a = 1\n")
        project.zestfile("""
            from zest import needs, source
            from zest_testing import record

            _private = source("config.toml")

            def wobble_use(c=needs(_private), d=needs(source("config.toml"))):
                record("wobble_use", c=[p.name for p in c], d=[p.name for p in d])
        """)
        everything = project.zest("--list", "--all")
        assert everything.ok, everything
        assert listed(everything.output, "wobble_use") and not listed(everything.output, "_private")
        named = project.zest("_private")
        assert named.code == 2 and "unknown task" in named.output, named
        r = project.zest("wobble_use")
        assert r.ok, r
        (event,) = project.events("wobble_use")
        assert event["c"] == ["config.toml"] and event["d"] == ["config.toml"]

    def test_static_source_can_be_run(self, project):
        """ "Tasks marked `@hidden`, which includes all sources, can still be run\""""
        # ASSUMPTION: running a static source by name evaluates it and succeeds.
        project.write("config.toml", "a = 1\n")
        project.zestfile("""
            from zest import source

            wobble_configs = source("config.toml")
        """)
        r = project.zest("wobble_configs")
        assert r.ok, r
        # Control: a name that isn't a task at all fails, so success above means the source was found.
        assert not project.zest("no_such_task_wobble").ok
