"""The pytest plugin: collects the `@test` tasks of `Zestfile.py` files and runs them through Zest's scheduler.

pytest loads this module through the `pytest11` entry point in every run, so it imports nothing of Zest's session,
executor or state layers until pytest collects a `Zestfile.py`.

Collection gives one item for each run of each `@test` task the Zestfile defines. The plugin replaces pytest's run
loop: ordinary items run first through pytest's own protocol, and the Zest items then run as the requested runs of
one Zest session for each project root. Each Zest item is reported to pytest when it ends, with its outcome
already known. See wiki Architecture §8, *pytest plugin*, and the guide's "Running tests with pytest".
"""

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import pytest

from zest.frontend import locate
from zest.surfaces import reports

if TYPE_CHECKING:
    # Annotation-only imports of modules that a pytest run without a Zestfile doesn't load.
    from zest.session.pytest_session import ItemResult, Point, PytestSession

SESSIONS = pytest.StashKey[dict[str, "PytestSession"]]()
"""The pytest config's store of the session of each project root, by root."""


LINE_ENDED = pytest.StashKey[bool]()
"""Whether the plugin has ended the last verbose line, so that the next item's line needs no newline before it."""


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the `--zest-rerun` option.

    Args:
        parser: pytest's option parser.
    """
    parser.getgroup("zest").addoption(
        "--zest-rerun",
        action="store_true",
        default=False,
        dest="zest_rerun",
        help="run the selected Zest tests and what they need again, ignoring the cache (`zest --rerun`)",
    )


def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> ZestfileCollector | None:
    """Collect a `Zestfile.py`.

    Args:
        file_path: A file pytest found.
        parent: The directory or package that holds it.

    Returns:
        A collector for the file when it is called `Zestfile.py`; None for any other file.
    """
    if file_path.name == locate.ZESTFILE:
        return ZestfileCollector.from_parent(parent, path=file_path)
    return None


def _session_for(config: pytest.Config, root: str) -> PytestSession:
    """Find the Zest session of a project root, starting one when this is its first use.

    Args:
        config: The pytest config, which holds the sessions of the run.
        root: The project root.

    Returns:
        The session.
    """
    # Imported here because it loads the executor and the state layer, which a pytest run without Zestfiles doesn't need.
    from zest.session.pytest_session import PytestSession

    sessions = config.stash.setdefault(SESSIONS, {})
    if root not in sessions:
        sessions[root] = PytestSession(root, str(config.invocation_params.dir), config.getoption("zest_rerun"))
    return sessions[root]


class ZestfileCollector(pytest.File):
    """A `Zestfile.py`, whose items are the runs of the `@test` tasks it defines."""

    def collect(self) -> Iterator[ZestItem]:
        """Load the Zestfile and make an item for each run of each test it defines.

        Sources that a test sweeps one of its own parameters over are evaluated here.

        Yields:
            The items, in the order the Zestfile defines the tests.

        Raises:
            pytest.Collector.CollectError: The Zestfile or one of the sources can't be loaded.
        """
        # Imported here because these modules load the executor and the state layer.
        from zest.core.errors import ZestError
        from zest.state.errors import StateError

        zestfile = str(self.path)
        session = _session_for(self.config, locate.project_root(zestfile))
        try:
            points = session.collect(zestfile)
        except (ZestError, StateError) as e:
            raise self.CollectError(str(e)) from e
        for point in points:
            name = f"{point.task}[{point.label}]" if point.label else point.task
            yield ZestItem.from_parent(self, name=name, point=point)


class ZestItem(pytest.Item):
    """One run of a `@test` task.

    It never runs through pytest's `runtest`: the plugin's run loop runs all Zest items together.
    """

    def __init__(self, name: str, parent: ZestfileCollector, point: Point) -> None:
        """Make an item for a point and give it the point's marks.

        Args:
            name: The item's name, such as `sim_passes[seed=3]`.
            parent: The collector of the Zestfile that defines the test.
            point: The test the item stands for.
        """
        super().__init__(name, parent)
        self.point = point
        for mark in point.marks:
            self.add_marker(getattr(pytest.mark, mark.name).with_args(*mark.args, **dict(mark.kwargs)))

    def runtest(self) -> None:
        """Refuse to run: Zest items run in the plugin's run loop.

        Raises:
            NotImplementedError: Always, since another run loop, such as pytest-xdist's, called it.
        """
        raise NotImplementedError("Zest tests run in the Zest plugin's run loop, which pytest-xdist replaces")

    def reportinfo(self) -> tuple[Path, int | None, str]:
        """Say where the test is for reports: its Zestfile, with no line.

        Returns:
            The Zestfile, no line number and the item's name.
        """
        return self.path, None, self.name


class _CachedReport(pytest.TestReport):
    """The report of a test that was found up to date or restored instead of run."""


def pytest_report_teststatus(
    report: pytest.CollectReport | pytest.TestReport,
) -> tuple[str, str, tuple[str, dict[str, bool]]] | None:
    """Mark the verbose line of a cached test.

    Args:
        report: A report pytest is about to show.

    Returns:
        The status of a cached test's `call` report: passed, shown as `PASSED (cached)`. None for any other
        report, which pytest words itself.
    """
    if isinstance(report, _CachedReport) and report.when == "call":
        return "passed", ".", ("PASSED (cached)", {"green": True})
    return None


def _reports(item: ZestItem, result: ItemResult) -> list[pytest.TestReport]:
    """Make the reports of pytest's setup, call and teardown phases for a Zest item.

    A failed test fails in its call phase. A test that didn't run because of an error fails in its setup phase,
    which pytest shows as an error.

    Args:
        item: The item.
        result: How its test ended.

    Returns:
        The reports, in the order of the phases.
    """
    # Imported here because it loads the executor and the state layer; an item exists only after it has been loaded.
    from zest.session.pytest_session import Verdict

    keywords: dict[str, Literal[1]] = {name: 1 for name in item.keywords}

    def report(
        when: Literal["setup", "call", "teardown"],
        outcome: Literal["passed", "failed"],
        text: str = "",
        cls: type[pytest.TestReport] = pytest.TestReport,
    ) -> pytest.TestReport:
        """Make one phase's report.

        Args:
            when: The phase: setup, call or teardown.
            outcome: passed or failed.
            text: What to show for a failed phase.
            cls: The report class.

        Returns:
            The report.
        """
        return cls(
            nodeid=item.nodeid,
            location=item.location,
            keywords=keywords,
            outcome=outcome,
            longrepr=text or None,
            when=when,
            duration=result.duration if when == "call" else 0.0,
        )

    text = reports.failed_test_report(result.failed, result.chain, result.repeated, result.log, result.message)
    if result.verdict == Verdict.ERROR:
        return [report("setup", "failed", text), report("teardown", "passed")]
    if result.verdict == Verdict.FAILED:
        return [report("setup", "passed"), report("call", "failed", text), report("teardown", "passed")]
    call = report("call", "passed", cls=_CachedReport if result.cached else pytest.TestReport)
    return [report("setup", "passed"), call, report("teardown", "passed")]


def _run_protocol(item: ZestItem, result: ItemResult) -> None:
    """Call pytest's per-item reporting hooks for a Zest item whose outcome is known.

    Zest items end in any order and not one after another, so in verbose mode the line of an item is started and
    ended here. pytest ends a line only when the next item starts, which would leave a finished test's line
    unfinished until the next one ends.

    Args:
        item: The item.
        result: How its test ended.
    """
    reporter = item.config.pluginmanager.get_plugin("terminalreporter")
    own_line = reporter is not None and reporter.showlongtestinfo
    if own_line:
        # pytest 9.2 types the argument as its `NodeId`, which it accepts as a plain string too.
        prefix = f"{item.config.cwd_relative_nodeid(item.nodeid)} "  # ty: ignore[invalid-argument-type]
        if item.config.stash.get(LINE_ENDED, False) and reporter.currentfspath is None:
            reporter.write(prefix)
            reporter.currentfspath = prefix  # tells the reporter that the line is started, so it doesn't start another
        else:
            reporter.write_ensure_prefix(prefix)
    item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
    for report in _reports(item, result):
        item.ihook.pytest_runtest_logreport(report=report)
    item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
    if own_line:
        reporter.ensure_newline()
        reporter.flush()
        item.config.stash[LINE_ENDED] = True


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> bool | None:
    """Run the selected items: ordinary ones through pytest's protocol, then the Zest ones through Zest.

    The Zest items of each project root run as the requested runs of one Zest session, which schedules them with
    its own parallelism and executors. Roots run one after another. pytest's reporting hooks are called for each
    Zest item when it ends. A failure stops the run only as `-x` and `--maxfail` say.

    Args:
        session: The pytest session.

    Returns:
        True when the plugin ran the items. None when there are no Zest items, so that pytest's own loop runs.

    Raises:
        pytest.Session.Interrupted: Collection had errors, or the run was stopped.
        pytest.Session.Failed: `--maxfail` failures happened.
    """
    zest_items = [item for item in session.items if isinstance(item, ZestItem)]
    if not zest_items:
        return None
    if session.testsfailed and not session.config.option.continue_on_collection_errors:
        raise session.Interrupted(
            f"{session.testsfailed} error{'s' if session.testsfailed != 1 else ''} during collection"
        )
    if session.config.option.collectonly:
        return True
    ordinary = [item for item in session.items if not isinstance(item, ZestItem)]
    for index, item in enumerate(ordinary):
        next_item = ordinary[index + 1] if index + 1 < len(ordinary) else None
        item.config.hook.pytest_runtest_protocol(item=item, nextitem=next_item)
        _stop_if_asked(session)
    by_root: dict[str, dict[tuple[str, str, str], ZestItem]] = {}
    for item in zest_items:
        by_root.setdefault(item.point.root, {})[item.point.key] = item
    for root, items in by_root.items():
        _run_root(session, root, items)
    return True


def _run_root(session: pytest.Session, root: str, items: dict[tuple[str, str, str], ZestItem]) -> None:
    """Run the Zest items of one project root in that root's Zest session.

    Args:
        session: The pytest session.
        root: The project root.
        items: The items of the root, by the key of their point, in pytest's order.

    Raises:
        pytest.Session.Failed: The number of failures reached `--maxfail`.
        pytest.Session.Interrupted: Something asked to stop the run.
    """

    def report(point: Point, result: ItemResult) -> None:
        """Report a point's item to pytest, and stop the run when pytest says to.

        Args:
            point: The point that ended.
            result: How it ended.
        """
        _run_protocol(items[point.key], result)
        _stop_if_asked(session)

    _session_for(session.config, root).run([item.point for item in items.values()], report)


def _stop_if_asked(session: pytest.Session) -> None:
    """Stop the run when `-x`, `--maxfail` or an interrupt asks for it, as pytest's own loop does.

    Args:
        session: The pytest session.

    Raises:
        pytest.Session.Failed: The number of failures reached `--maxfail`.
        pytest.Session.Interrupted: Something asked to stop the run.
    """
    if session.shouldfail:
        raise session.Failed(session.shouldfail)
    if session.shouldstop:
        raise session.Interrupted(session.shouldstop)
