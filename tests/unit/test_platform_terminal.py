"""The platform adapter's terminal operations: pseudo-terminals, their size and the mode of a terminal."""

import os
import sys

import pytest

from zest.platform import PlatformError, adapter

posix = pytest.mark.skipif(sys.platform == "win32", reason="pseudo-terminals are POSIX only")


@posix
def test_a_pseudo_terminal_has_a_master_and_a_slave_that_is_a_terminal():
    master, slave = adapter.open_pty()
    try:
        assert os.isatty(slave)
        os.write(master, b"x\n")
        assert os.read(slave, 1)
    finally:
        os.close(master)
        os.close(slave)


@posix
def test_the_size_of_a_terminal_is_set_and_read_back():
    master, slave = adapter.open_pty()
    try:
        adapter.set_window_size(master, 31, 97)
        assert adapter.window_size(slave) == (31, 97)
    finally:
        os.close(master)
        os.close(slave)


@posix
def test_the_size_of_something_that_isnt_a_terminal_is_an_error(tmp_path):
    with open(tmp_path / "f", "wb") as f, pytest.raises(OSError):
        adapter.window_size(f.fileno())


@posix
def test_typing_is_passed_on_without_echo_and_the_mode_is_given_back():
    import termios

    master, slave = adapter.open_pty()
    try:
        mode = adapter.pass_typing_through(slave)
        wanted = termios.ICANON | termios.ECHO
        assert termios.tcgetattr(slave)[3] & wanted == 0
        assert termios.tcgetattr(slave)[3] & termios.ISIG, "Ctrl-C still interrupts"
        adapter.restore_mode(slave, mode)
        assert termios.tcgetattr(slave)[3] & wanted == wanted
    finally:
        os.close(master)
        os.close(slave)


@posix
def test_the_mode_of_something_that_isnt_a_terminal_is_an_error(tmp_path):
    with open(tmp_path / "f", "wb") as f, pytest.raises(OSError):
        adapter.pass_typing_through(f.fileno())


@posix
def test_this_platform_has_pseudo_terminals():
    assert adapter.has_pty()


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows adapter")
def test_windows_has_no_pseudo_terminals():
    assert not adapter.has_pty()
    with pytest.raises(PlatformError):
        adapter.open_pty()
