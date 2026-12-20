"""The errors of a `@modifies` task whose files can't be put right (wiki Architecture §6, J29)."""

from zest.core import decide
from zest.session.planning import _stop_message, _unrestorable_message


def test_the_message_for_an_ambiguous_mix_names_the_files_and_the_ways_out():
    message = _stop_message("fmt", decide.Reason.AMBIGUOUS_STATE, ["/p/rtl/a.sv", "/p/rtl/b.sv"], "/p")
    assert "`rtl/a.sv`" in message and "`rtl/b.sv`" in message
    assert "more than one way" in message
    assert "--rerun" in message


def test_the_message_for_evicted_after_files_names_the_files():
    message = _stop_message("fmt", decide.Reason.AFTER_EVICTED, ["/p/rtl/a.sv"], "/p")
    assert "`rtl/a.sv`" in message and "no longer in the cache" in message and "--rerun" in message


def test_the_message_for_outputs_that_cant_be_restored_names_them_and_the_ways_out():
    message = _unrestorable_message("fmt", "/p", ["/p/out/a", "/p/out/b", "/p/out/c", "/p/out/d"])
    assert "`fmt`" in message and "`out/a`" in message and "1 more" in message
    assert "--rerun" in message and "before the first run" in message
