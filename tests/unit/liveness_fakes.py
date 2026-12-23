"""Stand-ins for the clock and the operating system, for the tests of liveness and claims."""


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
