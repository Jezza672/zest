"""The `@modifies` outcomes of the decision function (wiki Architecture §5 and §6, J29)."""

from zest.core import decide, ir

CACHED = ir.Flag.CACHED
A, B = "/p/a.sv", "/p/b.sv"


def record(name, before, after, stored=True):
    return decide.ModifiesRecord(name, tuple(sorted(before.items())), tuple(sorted(after.items())), stored)


def decision(current, *records, **facts):
    state = decide.ModifiesState(tuple(sorted(current.items())), tuple(records))
    facts.setdefault("flags", CACHED)
    return decide.action_for(decide.RunFacts(key=b"k", modifies=state, **facts))


def test_no_records_runs_on_content_it_hasnt_seen():
    assert decision({A: "o"}) == decide.Decision(decide.Action.RUN, decide.Reason.NEW_CONTENT)


def test_a_before_state_restores_its_after_state():
    rec = record("r1", {A: "o"}, {A: "n"})
    assert decision({A: "o"}, rec) == decide.Decision(decide.Action.RESTORE_AFTER, decide.Reason.BEFORE_STATE, ("r1",))


def test_a_before_state_whose_after_files_were_evicted_runs():
    rec = record("r1", {A: "o"}, {A: "n"}, stored=False)
    assert decision({A: "o"}, rec) == decide.Decision(decide.Action.RUN, decide.Reason.AFTER_EVICTED)


def test_an_after_state_is_skipped_even_when_its_files_were_evicted():
    rec = record("r1", {A: "o"}, {A: "n"}, stored=False)
    assert decision({A: "n"}, rec) == decide.Decision(decide.Action.SKIP, decide.Reason.AFTER_STATE, ("r1",))


def test_an_after_state_wins_over_another_records_before_state():
    first = record("r1", {A: "o"}, {A: "n"})
    second = record("r2", {A: "n"}, {A: "m"})
    assert decision({A: "n"}, first, second).action == decide.Action.SKIP
    assert decision({A: "n"}, second, first).action == decide.Action.SKIP


def test_content_that_matches_no_state_runs():
    rec = record("r1", {A: "o"}, {A: "n"})
    assert decision({A: "x"}, rec) == decide.Decision(decide.Action.RUN, decide.Reason.NEW_CONTENT)


def test_a_file_added_to_the_set_is_new_content():
    rec = record("r1", {A: "o"}, {A: "n"})
    assert decision({A: "n", B: "x"}, rec).reason == decide.Reason.NEW_CONTENT


def test_a_mix_of_before_and_after_files_is_completed():
    rec = record("r1", {A: "o1", B: "o2"}, {A: "n1", B: "n2"})
    assert decision({A: "o1", B: "n2"}, rec) == decide.Decision(
        decide.Action.COMPLETE, decide.Reason.MIXED_STATE, ("r1",)
    )


def test_a_mix_whose_after_files_were_evicted_stops_and_names_the_files():
    rec = record("r1", {A: "o1", B: "o2"}, {A: "n1", B: "n2"}, stored=False)
    result = decision({A: "o1", B: "n2"}, rec)
    assert result == decide.Decision(decide.Action.STOP, decide.Reason.AFTER_EVICTED, (A,))


def test_a_mix_that_two_records_complete_differently_stops_and_names_the_files():
    first = record("r1", {A: "o", B: "o"}, {A: "n", B: "n"})
    second = record("r2", {A: "o", B: "o"}, {A: "m", B: "n"})
    result = decision({A: "o", B: "n"}, first, second)
    assert result.action == decide.Action.STOP
    assert result.reason == decide.Reason.AMBIGUOUS_STATE
    assert result.detail == (A,)


def test_a_mix_that_two_records_complete_to_the_same_state_is_completed():
    first = record("r1", {A: "o", B: "o"}, {A: "n", B: "n"})
    second = record("r2", {A: "x", B: "o"}, {A: "n", B: "n"})
    result = decision({A: "o", B: "n"}, first, second)
    assert result.action == decide.Action.COMPLETE


def test_a_deleted_file_counts_as_a_state_of_that_file():
    rec = record("r1", {A: "o", B: "o"}, {A: "n"})
    assert decision({A: "o", B: "o"}, rec).action == decide.Action.RESTORE_AFTER
    assert decision({A: "n", B: "o"}, rec).action == decide.Action.COMPLETE
    assert decision({A: "o"}, rec).action == decide.Action.COMPLETE


def test_the_records_of_a_forced_rerun_chain_and_the_later_state_is_skipped():
    first = record("r1", {A: "s0"}, {A: "s1"})
    second = record("r2", {A: "s1"}, {A: "s2"})
    assert decision({A: "s0"}, first, second).action == decide.Action.RESTORE_AFTER
    assert decision({A: "s1"}, first, second).action == decide.Action.SKIP
    assert decision({A: "s2"}, first, second).action == decide.Action.SKIP


def test_always_rerun_and_not_cached_tasks_run_whatever_is_recorded():
    rec = record("r1", {A: "o"}, {A: "n"})
    assert decision({A: "n"}, rec, flags=CACHED | ir.Flag.ALWAYS).reason == decide.Reason.ALWAYS
    assert decision({A: "n"}, rec, rerun=True).reason == decide.Reason.RERUN


def test_an_after_state_with_several_records_chooses_one_whose_files_are_stored():
    evicted = record("r1", {A: "o"}, {A: "n"}, stored=False)
    kept = record("r2", {A: "m"}, {A: "n"})
    assert decision({A: "n"}, evicted, kept) == decide.Decision(decide.Action.SKIP, decide.Reason.AFTER_STATE, ("r2",))
