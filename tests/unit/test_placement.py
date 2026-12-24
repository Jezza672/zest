"""Which executors a run may go to: the `executor` setting, `@runs_on`, `required=True` and interactive runs."""

import sys

import pytest

from zest.core import ir
from zest.core.errors import CheckError, UsageError
from zest.core.resources import (
    LOCAL_EXECUTOR,
    Capacity,
    Demand,
    Offer,
    Unmet,
    exceeds_executors,
    unfilled_placeholder,
)
from zest.exec.resources import Budget
from zest.frontend import importhook
from zest.frontend.declarations import ExecutorDecl
from zest.frontend.settings import Settings
from zest.session import loading
from zest.session.placement import ExecutorScopes, Placement
from zest.surfaces import args as argmod

LOCAL = Capacity({"cpus": 4}, max_jobs=4)
ROOT = "/z"


def farm(name, submit="x {command}", interactive=None, max_jobs=None, **resources):
    return ExecutorDecl(name, submit, interactive, None, max_jobs, tuple(resources.items()))


class WithInteractive:
    def submit(self, command, resources): ...

    def submit_interactive(self, command, resources): ...


def python_farm(name):
    return ExecutorDecl(name, None, None, WithInteractive(), None, ())


def task(runs_on=(), required=False, kind=ir.Kind.TASK):
    return ir.TaskSpec(
        id=ir.task_id("t"),
        full_path="/z:t",
        locator=ir.Locator("/z", "m", "t"),
        kind=kind,
        flags=ir.Flag.REQUIRED if required else ir.Flag(0),
        name="t",
        runs_on=tuple(runs_on),
    )


def placement(chosen=None, **executors):
    return Placement(ExecutorScopes({ROOT: executors}, {}, ROOT), LOCAL, chosen)


FARMS = {"farm": farm("farm"), "other": farm("other")}


def test_a_task_runs_locally_unless_it_says_otherwise():
    assert placement(None, **FARMS).names_for(task(), False) == (LOCAL_EXECUTOR,)


def test_runs_on_gives_the_default_executors_in_order():
    assert placement(None, **FARMS).names_for(task(("farm", "local")), False) == ("farm", "local")


def test_the_setting_replaces_the_executors_of_every_task():
    p = placement(("farm",), **FARMS)
    assert p.names_for(task(), False) == ("farm",)
    assert p.names_for(task(("other",)), False) == ("farm",)


def test_the_setting_keeps_its_order():
    assert placement(("farm", "local"), **FARMS).names_for(task(), False) == ("farm", "local")


def test_all_is_local_then_every_declared_executor():
    assert placement(("all",), **FARMS).names_for(task(), False) == ("local", "farm", "other")
    assert placement(("all",), **FARMS).chosen == ("local", "farm", "other")


def test_a_required_task_runs_only_on_its_executors_whatever_the_setting_says():
    p = placement(("local", "farm"), **FARMS)
    assert p.names_for(task(("farm",), required=True), False) == ("farm",)
    assert placement(("all",), **FARMS).names_for(task(("farm",), required=True), False) == ("farm",)


def test_a_required_task_keeps_those_of_its_executors_that_are_in_use():
    p = placement(("farm",), **FARMS)
    assert p.names_for(task(("farm", "other"), required=True), False) == ("farm",)
    assert p.names_for(task(("other", "farm"), required=True), False) == ("farm",)


def test_a_required_task_with_none_of_its_executors_in_use_is_an_error_naming_it():
    with pytest.raises(CheckError, match="`t` runs only on `farm`, and none of them is in use"):
        placement(("local",), **FARMS).names_for(task(("farm",), required=True), False)


def test_a_required_task_without_a_setting_runs_on_its_own_executors():
    assert placement(None, **FARMS).names_for(task(("farm",), required=True), False) == ("farm",)


def test_a_source_always_runs_locally():
    assert placement(("farm",), **FARMS).names_for(task(kind=ir.Kind.SOURCE), False) == (LOCAL_EXECUTOR,)


def test_an_executor_the_setting_names_but_nothing_declares_is_an_error_with_a_suggestion():
    with pytest.raises(UsageError, match="names `farn`.*Did you mean `farm`"):
        placement(("farn",), **FARMS)


def test_an_executor_a_task_names_but_nothing_declares_is_an_error():
    with pytest.raises(UsageError, match="`t` runs on `nothere`"):
        placement(None, **FARMS).names_for(task(("nothere",)), False)


def test_an_interactive_run_goes_only_to_executors_that_can_run_it():
    p = placement(None, farm=farm("farm", interactive="x -i {command}"), plain=farm("plain"), py=python_farm("py"))
    assert p.names_for(task(("plain", "farm", "py", "local")), True) == ("farm", "py", "local")


def test_an_interactive_run_with_no_such_executor_runs_locally():
    assert placement(None, **FARMS).names_for(task(("farm",)), True) == (LOCAL_EXECUTOR,)


def test_an_interactive_run_runs_locally_when_the_setting_leaves_out_local_and_no_chosen_executor_can_run_it():
    p = placement(("farm", "other"), **FARMS)
    assert p.names_for(task(), True) == (LOCAL_EXECUTOR,)
    assert p.names_for(task(("farm",)), True) == (LOCAL_EXECUTOR,)


def test_an_interactive_run_goes_to_the_chosen_executors_that_can_run_it():
    p = placement(("plain", "farm"), plain=farm("plain"), farm=farm("farm", interactive="x -i {command}"))
    assert p.names_for(task(), True) == ("farm",)


def test_a_required_interactive_run_with_no_such_executor_is_an_error():
    with pytest.raises(
        CheckError, match="`t` is interactive and runs only on `farm`, which have no interactive command"
    ):
        placement(None, **FARMS).names_for(task(("farm",), required=True), True)


def test_offers_list_local_then_the_declared_executors_with_their_placeholders():
    p = placement(None, farm=farm("farm", "x --mem {mem_gb} --cpus {cpus} -- {command}", max_jobs=3, mem_gb=16))
    local, declared = p.offers()
    assert local == Offer("local", LOCAL)
    assert declared == Offer("farm", Capacity({"mem_gb": 16}, 3), ("mem_gb", "cpus"))


def test_the_placeholders_of_the_interactive_template_are_offered_too_each_once():
    decl = farm("farm", "x --cpus {cpus} {command}", interactive="x -i --mem {mem_gb} --cpus {cpus} {command}")
    assert placement(None, farm=decl).offers()[1].placeholders == ("cpus", "mem_gb")


def test_a_template_that_isnt_valid_is_an_error_when_the_offers_are_made():
    with pytest.raises(UsageError, match="isn't valid"):
        placement(None, farm=farm("farm", "x {command")).offers()


def test_a_python_executor_has_no_placeholders():
    assert placement(None, py=python_farm("py")).offers()[1].placeholders == ()


# resources against the executors of a run ------------------------------------------------------------------


def test_only_the_executors_of_a_run_count_for_what_it_may_use():
    offers = [Offer("local", Capacity({"mem_gb": 8})), Offer("farm", Capacity({"mem_gb": 64}))]
    big = Demand({"cpus": 1, "mem_gb": 32}, {})
    assert exceeds_executors(big, offers) is None  # the farm has enough
    assert exceeds_executors(big._replace(executors=("local",)), offers) == Unmet("mem_gb", 32, 8, "local")


def test_a_placeholder_without_an_amount_is_found_among_the_executors_of_the_run_only():
    offers = [Offer("local", LOCAL), Offer("farm", Capacity({}), ("mem_gb",))]
    demand = Demand({"cpus": 1}, {})
    found = unfilled_placeholder(demand._replace(executors=("farm",)), offers)
    assert found is not None and (found.executor, found.resource) == ("farm", "mem_gb")
    assert unfilled_placeholder(demand._replace(executors=("local",)), offers) is None
    assert unfilled_placeholder(demand._replace(executors=("farm",)), offers[:1]) is None
    assert unfilled_placeholder(Demand({"cpus": 1, "mem_gb": 2}, {}, ("farm",)), offers) is None


# the budget over the executors of a run ----------------------------------------------------------------------


def test_a_run_goes_to_the_first_of_its_own_executors_with_room():
    budget = Budget([Capacity({"cpus": 1}), Capacity({"cpus": 1}), Capacity({"cpus": 1})])
    demand = Demand({"cpus": 1}, {})
    assert budget.place(demand, candidates=[2, 1]) == 2
    budget.take(2, demand)
    assert budget.place(demand, candidates=[2, 1]) == 1
    budget.take(1, demand)
    assert budget.place(demand, candidates=[2, 1]) is None
    assert budget.place(demand) == 0


def test_a_large_run_waits_for_the_first_of_its_own_executors_to_empty():
    budget = Budget([Capacity({"cpus": 4}), Capacity({"cpus": 2})])
    budget.take(1, Demand({"cpus": 1}, {}))
    large = Demand({"cpus": 3}, {})
    assert budget.too_large(large, [1])
    assert not budget.too_large(large, [0, 1])
    assert budget.place(large, candidates=[1]) is None
    assert budget.place(Demand({"cpus": 1}, {}), large_waiting=True, candidates=[1, 0]) == 0


def test_only_one_run_that_needs_the_terminal_is_on_it_at_a_time_whatever_the_executor():
    budget = Budget([Capacity({"cpus": 4}), Capacity({"cpus": 4})])
    ui = Demand({"cpus": 1}, {}, terminal=True)
    plain = Demand({"cpus": 1}, {})
    index = budget.place(ui)
    assert index is not None
    first = budget.take(index, ui)
    assert budget.place(ui) is None
    assert budget.place(ui, candidates=[1]) is None
    assert budget.place(plain) is not None, "a run that doesn't need the terminal isn't held up"
    budget.give_back(first)
    assert budget.place(ui) is not None


def test_a_pool_is_counted_across_the_executors_of_a_run():
    budget = Budget([Capacity({}), Capacity({})])
    demand = Demand({"cpus": 1, "lic": 1}, {"lic": 1})
    charge = budget.take(0, demand)
    assert budget.place(demand, candidates=[1]) is None
    budget.give_back(charge)
    assert budget.place(demand, candidates=[1]) == 1


# the executor setting ---------------------------------------------------------------------------------------


def settings(root, flags=None, environ=None):
    return Settings(str(root), flags or {}, environ or {})


def test_the_executor_setting_is_none_when_nothing_sets_it(tmp_path):
    assert settings(tmp_path).executor() is None


@pytest.mark.parametrize(
    ("flags", "expected"),
    [("farm", ("farm",)), ("local,farm", ("local", "farm")), (" local , farm ", ("local", "farm")), ("all", ("all",))],
)
def test_a_flag_or_variable_gives_names_separated_by_commas(tmp_path, flags, expected):
    assert settings(tmp_path, {"executor": flags}).executor() == expected
    assert settings(tmp_path, environ={"ZEST_EXECUTOR": flags}).executor() == expected


def test_a_file_gives_a_name_or_a_list(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.zest]\nexecutor = ["local", "farm"]\n')
    assert settings(tmp_path).executor() == ("local", "farm")
    (tmp_path / "pyproject.toml").write_text('[tool.zest]\nexecutor = "farm"\n')
    assert settings(tmp_path).executor() == ("farm",)


def test_the_flag_beats_the_file(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.zest]\nexecutor = "farm"\n')
    assert settings(tmp_path, {"executor": "local"}).executor() == ("local",)


@pytest.mark.parametrize("text", [",", "local,,farm", " "])
def test_an_empty_name_is_refused_naming_the_flag(tmp_path, text):
    with pytest.raises(UsageError, match="`--on` has to be an executor name"):
        settings(tmp_path, {"executor": text}).executor()


def test_a_value_from_a_file_that_isnt_text_or_a_list_of_text_is_refused_naming_the_setting(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.zest]\nexecutor = 3\n")
    with pytest.raises(UsageError, match="`executor` has to be an executor name"):
        settings(tmp_path).executor()


# the executors of the whole project ---------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "Zestfile.py").write_text(
        "from zest import executor\n"
        'executor("farm", submit="root-submit {command}")\n'
        'executor("rootonly", submit="root-only {command}")\n'
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Zestfile.py").write_text(
        "from zest import executor\n"
        'executor("farm", submit="sub-submit {command}")\n'
        'executor("subonly", submit="sub-only {command}")\n'
        "def t(): pass\n"
    )
    yield tmp_path
    for name in [n for n in sys.modules if n.startswith("zest.zestfiles.")]:
        del sys.modules[name]
    importhook._State.root = None
    importhook._State.sources.clear()


def test_the_root_zestfiles_executors_are_known_from_a_subdirectory_and_each_zestfile_sees_its_own_first(project):
    args = argmod.parse(["--on", "rootonly,subonly", "t"])
    located = loading.locate_project(args, str(project / "sub"))
    zestfiles = loading.load(located, args, loading.project_settings(located, args))
    assert located.zestfile == str(project / "sub" / "Zestfile.py")
    assert list(zestfiles.executors) == ["farm", "rootonly", "farm@sub", "subonly"]
    assert zestfiles.executors["farm"].submit == "root-submit {command}"
    assert zestfiles.executors["farm@sub"].submit == "sub-submit {command}"
    assert zestfiles.placement.chosen == ("rootonly", "subonly")
    assert zestfiles.placement is zestfiles.placement


def test_an_executor_a_task_names_means_the_declaration_of_its_zestfile_even_when_the_root_declares_the_name(project):
    args = argmod.parse(["t"])
    located = loading.locate_project(args, str(project / "sub"))
    zestfiles = loading.load(located, args, loading.project_settings(located, args))
    sub, root = str(project / "sub" / "Zestfile.py"), str(project / "Zestfile.py")
    assert zestfiles.placement.names_for(task_in(sub, ("farm",)), False) == ("farm@sub",)
    assert zestfiles.placement.names_for(task_in(root, ("farm",)), False) == ("farm",)


# what a name means in each Zestfile ---------------------------------------------------------------------------

ROOT_FILE = "/p/Zestfile.py"
LIB_FILE = "/p/lib/Zestfile.py"
INNER_FILE = "/p/lib/inner/Zestfile.py"
OTHER_FILE = "/p/other/Zestfile.py"


def task_in(zestfile, runs_on=()):
    return ir.TaskSpec(
        id=ir.task_id("t"),
        full_path=f"{zestfile}:t",
        locator=ir.Locator(zestfile, "m", "t"),
        kind=ir.Kind.TASK,
        flags=ir.Flag(0),
        name="t",
        runs_on=tuple(runs_on),
    )


def scoped(chosen=None, **declared):
    """A placement of the Zestfiles above, where `lib` includes `inner` and the root includes `lib`."""
    return Placement(
        ExecutorScopes(
            {path: {name: farm(name, f"{path} {{command}}") for name in names} for path, names in declared.items()},
            {INNER_FILE: LIB_FILE, LIB_FILE: ROOT_FILE},
            ROOT_FILE,
        ),
        LOCAL,
        chosen,
    )


def test_a_task_uses_the_executor_of_its_own_zestfile_before_one_of_the_same_name_that_includes_it():
    p = scoped(**{ROOT_FILE: ["farm"], LIB_FILE: ["farm"]})
    assert p.names_for(task_in(LIB_FILE, ("farm",)), False) == ("farm@lib",)
    assert p.names_for(task_in(INNER_FILE, ("farm",)), False) == ("farm@lib",)
    assert p.names_for(task_in(ROOT_FILE, ("farm",)), False) == ("farm",)


def test_a_name_the_zestfile_doesnt_declare_means_the_one_of_the_zestfile_that_includes_it_or_of_the_root():
    p = scoped(**{ROOT_FILE: ["farm", "rootonly"], LIB_FILE: ["libonly"]})
    assert p.names_for(task_in(INNER_FILE, ("libonly",)), False) == ("libonly",)
    assert p.names_for(task_in(INNER_FILE, ("rootonly",)), False) == ("rootonly",)
    assert p.names_for(task_in(OTHER_FILE, ("rootonly",)), False) == ("rootonly",)


def test_a_name_only_a_zestfile_that_isnt_seen_declares_is_an_error_naming_where():
    p = scoped(**{ROOT_FILE: ["farm"], OTHER_FILE: ["otheronly"]})
    with pytest.raises(UsageError, match="doesn't see an executor called `otheronly`.*`other/Zestfile.py`"):
        p.names_for(task_in(LIB_FILE, ("otheronly",)), False)


def test_the_setting_gives_a_task_only_the_executors_its_zestfile_sees():
    p = scoped(("local", "libonly", "farm"), **{ROOT_FILE: ["farm"], LIB_FILE: ["libonly"]})
    assert p.names_for(task_in(LIB_FILE), False) == ("local", "libonly", "farm")
    assert p.names_for(task_in(ROOT_FILE), False) == ("local", "farm")


def test_all_gives_a_task_local_and_the_executors_its_zestfile_sees():
    p = scoped(("all",), **{ROOT_FILE: ["farm"], LIB_FILE: ["libonly", "farm"]})
    assert p.chosen == ("local", "farm", "libonly")
    assert p.names_for(task_in(LIB_FILE), False) == ("local", "farm@lib", "libonly")
    assert p.names_for(task_in(ROOT_FILE), False) == ("local", "farm")


def test_a_task_that_sees_none_of_the_executors_of_the_setting_is_an_error():
    p = scoped(("libonly",), **{ROOT_FILE: ["farm"], LIB_FILE: ["libonly"]})
    with pytest.raises(CheckError, match="`t` can't use any of the executors in the `executor` setting"):
        p.names_for(task_in(ROOT_FILE), False)
