"""Heartbeats and the judgement of whether the holder of a claim is alive (wiki Architecture §6, *Claims*; J31)."""

import os
import time

import pytest

from zest.state import live
from zest.state.layout import Layout


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeMachine:
    """A machine with a boot id, a PID namespace and a table of processes: pid -> start time, and stopped ones."""

    def __init__(self, boot="boot-1", namespace="ns-1"):
        self.boot = boot
        self.namespace = namespace
        self.processes: dict[int, int] = {}
        self.stopped: set[int] = set()

    def boot_id(self):
        return self.boot

    def pid_namespace(self):
        return self.namespace

    def is_alive(self, pid):
        return pid in self.processes  # a stopped process still exists

    def start_time(self, pid):
        return self.processes.get(pid, -1)


@pytest.fixture
def layout(tmp_path):
    lay = Layout(str(tmp_path))
    os.makedirs(lay.live)
    return lay


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def machine():
    return FakeMachine()


def who(pid=100, start=7, boot="boot-1", namespace="ns-1", beat="inv.run"):
    return live.Identity(boot, namespace, pid, start, beat)


def observer(layout, clock, machine, timeout=60.0):
    return live.Observer(layout, clock=clock, machine=machine, timeout=timeout)


# the timeout and the heartbeat interval ---------------------------------------------------------------------


def test_the_timeout_is_60_seconds_and_a_beat_comes_every_10(monkeypatch):
    monkeypatch.delenv(live.TIMEOUT_VARIABLE, raising=False)
    assert live.heartbeat_timeout() == 60.0
    assert live.heartbeat_interval() == 10.0


def test_the_test_switch_shortens_the_timeout_and_the_interval(monkeypatch):
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, "3")
    assert live.heartbeat_timeout() == 3.0
    assert live.heartbeat_interval() == 0.5


# the same machine: the process is asked ---------------------------------------------------------------------


def test_a_process_on_this_machine_is_alive_while_it_exists(layout, clock, machine):
    machine.processes[100] = 7
    assert observer(layout, clock, machine).alive(who()) is True


def test_a_process_that_is_gone_is_dead_at_once_whatever_its_heartbeat_says(layout, clock, machine):
    live.register(layout, "inv.run")  # a heartbeat file that was fresh a moment ago
    assert observer(layout, clock, machine).alive(who()) is False


def test_a_process_with_another_start_time_is_a_different_process_that_reused_the_id(layout, clock, machine):
    machine.processes[100] = 9
    assert observer(layout, clock, machine).alive(who(start=7)) is False


def test_a_process_stopped_with_ctrl_z_counts_as_alive(layout, clock, machine):
    machine.processes[100] = 7
    machine.stopped.add(100)
    watcher = observer(layout, clock, machine)
    clock.advance(10_000)
    assert watcher.alive(who()) is True


def test_a_platform_that_cannot_tell_the_start_time_trusts_the_process_id(layout, clock, machine):
    machine.processes[100] = 123
    assert observer(layout, clock, machine).alive(who(start=-1)) is True


# another machine: the heartbeat is watched ------------------------------------------------------------------


@pytest.mark.parametrize(
    "identity",
    [
        who(boot="boot-2"),
        who(namespace="ns-2"),
        who(boot=""),
    ],
    ids=["another boot", "another PID namespace", "no boot id"],
)
def test_a_holder_elsewhere_is_alive_until_its_heartbeat_stays_the_same_for_the_timeout(
    layout, clock, machine, identity
):
    machine.processes[100] = 7  # a process with this id exists here, but it is somebody else's
    live.register(layout, "inv.run")
    watcher = observer(layout, clock, machine, timeout=60)
    assert watcher.alive(identity) is True
    clock.advance(59)
    assert watcher.alive(identity) is True
    clock.advance(1)
    assert watcher.alive(identity) is False


def test_a_changed_heartbeat_starts_the_count_again(layout, clock, machine):
    path = live.register(layout, "inv.run")
    watcher = observer(layout, clock, machine, timeout=60)
    identity = who(boot="other")
    assert watcher.alive(identity)
    clock.advance(50)
    with open(path, "wb") as f:
        f.write(b"counter 1\n")
    assert watcher.alive(identity)
    clock.advance(50)
    assert watcher.alive(identity)
    clock.advance(10)
    assert not watcher.alive(identity)


def test_a_missing_heartbeat_is_dead_after_the_timeout_too(layout, clock, machine):
    watcher = observer(layout, clock, machine, timeout=60)
    identity = who(boot="other")
    assert watcher.alive(identity)
    clock.advance(60)
    assert not watcher.alive(identity)


def test_only_change_counts_so_the_waiters_clock_is_the_only_clock_used(layout, clock, machine):
    """The heartbeat's content is compared, never a time that another machine wrote."""
    path = live.register(layout, "inv.run")
    os.utime(path, (1, 1))  # a file time far in the past says nothing
    assert observer(layout, clock, machine).alive(who(boot="other"))


# the heartbeat file -----------------------------------------------------------------------------------------


def test_registering_makes_a_file_that_unregistering_removes(layout):
    path = live.register(layout, "inv")
    assert live.read_beat(layout, "inv") is not None
    live.unregister(path)
    live.unregister(path)  # already gone: ignored
    assert live.read_beat(layout, "inv") is None


def test_the_heartbeat_thread_changes_the_file_every_interval_and_stops(layout, monkeypatch):
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, "0.3")  # a beat every 0.05 seconds
    path = live.register(layout, "inv")
    first = live.read_beat(layout, "inv")
    beat = live.Heartbeat(path)
    beat.start()
    deadline = time.monotonic() + 5
    while live.read_beat(layout, "inv") == first and time.monotonic() < deadline:
        time.sleep(0.01)
    beat.stop()
    assert live.read_beat(layout, "inv") != first
    stopped = live.read_beat(layout, "inv")
    time.sleep(0.2)
    assert live.read_beat(layout, "inv") == stopped


def test_the_check_runs_before_each_rewrite(layout, monkeypatch):
    monkeypatch.setenv(live.TIMEOUT_VARIABLE, "0.3")
    path = live.register(layout, "inv")
    order = []
    beat = live.Heartbeat(path, lambda: order.append(live.read_beat(layout, "inv")))
    beat.start()
    deadline = time.monotonic() + 5
    while len(order) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    beat.stop()
    assert len(order) >= 2
    assert order[0] != order[1]  # each check saw the file as the previous beat left it
