"""Claims on what runs write, kept as files in `.zest/claims/` (wiki Architecture §6, *Claims*, and J30, J31).

A claim says that an invocation, or a run of it, is about to write a place. Three things can be claimed:

- A **path**: an output directory or a `@creates` path. It excludes claims on the same path, on anything inside
  it and on anything that contains it.
- A **pattern**: the files a `@modifies` task edits, as an absolute glob such as `/proj/rtl/**/*.sv`. It excludes
  a path that might hold a file the pattern matches, and a pattern that might match the same files. Nothing
  lists the files, so the exclusion is decided from the names alone and errs towards excluding.
- A **key**: the cache key of a cached run that writes nothing, so that two invocations don't both run it.

The files in `claims/` are:

- `c-<digest>`: the claim itself, created with an exclusive create. It names the holder: the invocation, the run,
  the process and the heartbeat that shows it is alive.
- `m-<digest of a directory>/<digest of a claim>`: a marker, which says that this claim is somewhere below the
  directory. A claim makes one under each directory above the path it claims, or above a pattern's literal
  directory.
- `p-<digest of a directory>/<digest of a claim>`: a pattern registered at its literal directory, the part of
  the pattern before the first wildcard. A claim that could fall under the pattern finds it by looking here for
  each directory on its way up.
- `t-<claim id>-<n>`: the take-over marker of a claim that is dead. Only one waiter can create it.

Everything is made by creating before checking, on both sides, so two claimers that are about to exclude each
other can't both miss the other: whichever checks second sees the first. When that happens to both, both give
back what they took and the caller tries again later.
"""

import hashlib
import json
import os
import re
import secrets
import uuid
from collections.abc import Callable, Iterator, Sequence
from enum import StrEnum
from functools import lru_cache
from typing import NamedTuple

from zest.state import atomic, live, records
from zest.state.layout import Layout

FORMAT = 1
"""The version of the claim file's format."""


class Kind(StrEnum):
    """What a claim is on."""

    PATH = "path"
    PATTERN = "pattern"
    KEY = "key"


class Wanted(NamedTuple):
    """Something a run needs to claim."""

    kind: Kind
    text: str
    """The absolute path, the absolute glob, or the hex of the cache key."""


class Holder(NamedTuple):
    """Who holds a claim."""

    invocation: str
    """The id of the invocation."""
    run: str
    """The id of the run; the run the claim is for, also before it has started."""
    log: str
    """Absolute path of the run's live log, which a waiting invocation follows."""
    values: tuple[tuple[str, str, bool], ...]
    """The run's parameter values as (name, text, keyed); an `Unkeyed` value has `keyed` false."""
    who: live.Identity
    """The process that holds the claim, and the heartbeat that shows it is alive."""

    @property
    def started(self) -> bool:
        """Whether the run has started, so that its own heartbeat, and not its invocation's, counts."""
        return self.who.beat != self.invocation


UNKNOWN_HOLDER = Holder("", "", "", (), live.Identity("", "", 0, -1, ""))
"""Stands for a holder whose claim file is still empty: the file is created before the holder's details are written."""


class Previous(NamedTuple):
    """A holder whose claim was taken over, and the state of its heartbeat at that moment."""

    who: live.Identity
    """The process that held the claim."""
    seen: bytes | None
    """The content of its heartbeat file when the claim was taken over; None when there was no such file."""


class ClaimRef(NamedTuple):
    """A claim that a run holds, as the work item carries it to the job."""

    kind: Kind
    text: str
    id: str
    """The claim's unique identity. A claim that names another id in its file has been taken over."""
    group: str
    """Names the claims that were taken together; claims of one group don't exclude each other."""
    previous: tuple[Previous, ...] = ()
    """The dead holders whose claims were taken over to make this one."""


class Taken(NamedTuple):
    """Every claim of a run is held."""

    refs: tuple[ClaimRef, ...]


class Held(NamedTuple):
    """A claim of a run is held by someone else, and the run has to wait."""

    holder: Holder


class Record(NamedTuple):
    """The content of a claim file."""

    wanted: Wanted
    id: str
    group: str
    holder: Holder


class Unreadable(NamedTuple):
    """A claim file whose content isn't a record yet, because its creator hasn't written the details."""

    content: bytes


# names ------------------------------------------------------------------------------------------------------


def _digest(kind: Kind, text: str) -> str:
    """Name a claim, a directory of markers or a directory of registrations.

    Args:
        kind: What is claimed.
        text: The path, pattern or key.

    Returns:
        The first 32 hex digits of a digest of both.
    """
    return hashlib.sha256(f"{kind}\0{text}".encode()).hexdigest()[:32]


def _claim_file(layout: Layout, wanted: Wanted) -> str:
    """Find the file that holds a claim.

    Args:
        layout: The project's `.zest/`.
        wanted: What is claimed.

    Returns:
        The path of the claim file.
    """
    return os.path.join(layout.claims, f"c-{_digest(*wanted)}")


def _marker_dir(layout: Layout, directory: str) -> str:
    """Find the directory of markers for claims below a directory.

    Args:
        layout: The project's `.zest/`.
        directory: The absolute path of the directory.

    Returns:
        The path of the markers' directory.
    """
    return os.path.join(layout.claims, f"m-{_digest(Kind.PATH, directory)}")


def _registration_dir(layout: Layout, directory: str) -> str:
    """Find the directory of the patterns whose literal directory is a directory.

    Args:
        layout: The project's `.zest/`.
        directory: The absolute path of the literal directory.

    Returns:
        The path of the registrations' directory.
    """
    return os.path.join(layout.claims, f"p-{_digest(Kind.PATH, directory)}")


def ancestors(path: str) -> list[str]:
    """List the directories above a path.

    Args:
        path: An absolute normalised path.

    Returns:
        The parent, its parent and so on up to the root, nearest first. Empty for the root.
    """
    found = []
    while True:
        parent = os.path.dirname(path)
        if parent == path:
            return found
        found.append(parent)
        path = parent


def literal_directory(pattern: str) -> str:
    """Find the directory a glob starts from.

    Args:
        pattern: An absolute glob with `/` or the platform's separator between components.

    Returns:
        The components before the first one with a `*` or `?`; the root when the first component has one.
    """
    kept = []
    for part in pattern.split(os.sep):
        if "*" in part or "?" in part:
            break
        kept.append(part)
    return os.sep.join(kept) or os.sep


def _contains(outer: str, inner: str) -> bool:
    """Say whether a path is a directory or is inside it.

    Args:
        outer: The directory.
        inner: The path to test.

    Returns:
        True when `inner` is `outer` or below it.
    """
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


@lru_cache(maxsize=512)
def _component(pattern: str) -> re.Pattern[str]:
    """Compile one component of a glob, in which `*` is any characters and `?` one.

    Args:
        pattern: The component.

    Returns:
        The expression that matches a name exactly.
    """
    return re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern), re.DOTALL)


def _could_match(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """Say whether some file below a path, or the path itself, can match a glob.

    Args:
        pattern: The glob's components.
        path: The path's components. The path may be a directory.

    Returns:
        True when the path is what the pattern matches, or a directory the pattern may match something in.
    """
    if not path:
        return True
    if not pattern:
        return False
    if pattern[0] == "**":
        return _could_match(pattern[1:], path) or _could_match(pattern, path[1:])
    return _component(pattern[0]).fullmatch(path[0]) is not None and _could_match(pattern[1:], path[1:])


def may_overlap(pattern: str, path: str) -> bool:
    """Say whether a path might hold a file that a glob matches.

    The path may be a directory, whose files aren't known, so it is a possible overlap when the glob can match
    anything below it. Names starting with a dot, and the directories `**` doesn't enter, aren't taken into
    account, which only makes the answer more cautious.

    Args:
        pattern: An absolute glob.
        path: An absolute path.

    Returns:
        True when the path may contain a file the glob matches, or may be one.
    """
    return _could_match(tuple(pattern.split(os.sep)), tuple(path.split(os.sep)))


def excludes(first: Wanted, second: Wanted) -> bool:
    """Say whether two claims can't be held at once.

    Args:
        first: One claim.
        second: Another.

    Returns:
        For two paths, whether one is inside the other. For a pattern and a path, whether the path may hold a file
        the pattern matches. For two patterns, whether the directories they start from nest. For keys, whether
        they are the same.
    """
    kinds = {first.kind, second.kind}
    if Kind.KEY in kinds:
        return first == second
    if kinds == {Kind.PATH}:
        return _contains(first.text, second.text) or _contains(second.text, first.text)
    if kinds == {Kind.PATTERN}:
        one, other = literal_directory(first.text), literal_directory(second.text)
        return _contains(one, other) or _contains(other, one)
    pattern, path = (first, second) if first.kind == Kind.PATTERN else (second, first)
    return may_overlap(pattern.text, path.text)


# files ------------------------------------------------------------------------------------------------------


def _encode(wanted: Wanted, claim_id: str, group: str, holder: Holder) -> bytes:
    """Write the bytes of a claim file.

    Args:
        wanted: What is claimed.
        claim_id: The claim's unique identity.
        group: The group the claim was taken in.
        holder: Who holds it.

    Returns:
        The JSON bytes.
    """
    return json.dumps(
        {
            "format": FORMAT,
            "kind": wanted.kind,
            "text": wanted.text,
            "id": claim_id,
            "group": group,
            "holder": {
                "invocation": holder.invocation,
                "run": holder.run,
                "log": holder.log,
                "values": [list(v) for v in holder.values],
                "boot": holder.who.boot,
                "namespace": holder.who.namespace,
                "pid": holder.who.pid,
                "start": holder.who.start,
                "beat": holder.who.beat,
            },
        }
    ).encode()


def _decode(data: bytes) -> Record | Unreadable:
    """Read the bytes of a claim file.

    Args:
        data: The file's bytes.

    Returns:
        The record, or `Unreadable` when the bytes aren't a record of this format, which is what a file that
        was created a moment ago looks like.
    """
    raw = records.parse_json(data, FORMAT)
    if raw is None:
        return Unreadable(data)
    held = raw["holder"]
    who = live.Identity(held["boot"], held["namespace"], held["pid"], held["start"], held["beat"])
    values = tuple((name, text, keyed) for name, text, keyed in held["values"])
    holder = Holder(held["invocation"], held["run"], held["log"], values, who)
    return Record(Wanted(Kind(raw["kind"]), raw["text"]), raw["id"], raw["group"], holder)


def _read(path: str) -> Record | Unreadable | None:
    """Read a claim file.

    Args:
        path: The claim file.

    Returns:
        The record, `Unreadable` for a file that isn't complete, or None when there is no such file.
    """
    try:
        with open(path, "rb") as f:
            return _decode(f.read())
    except FileNotFoundError:
        return None


def _create(path: str, data: bytes) -> bool:
    """Create a claim file if the name is free, and write the holder's details into it afterwards.

    A reader that comes between the two steps sees an empty file, which counts as held and alive (J31).

    Args:
        path: The claim file.
        data: Its content.

    Returns:
        Whether this call created the file.
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)
    return True


def _remove(path: str) -> None:
    """Delete a file, ignoring one that is already gone.

    Args:
        path: The file.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _touch(directory: str, name: str) -> None:
    """Create an empty file in a directory, which is made first when it doesn't exist. A file that exists stays.

    Args:
        directory: The directory.
        name: The file's name.
    """
    os.makedirs(directory, exist_ok=True)
    try:
        os.close(os.open(os.path.join(directory, name), os.O_WRONLY | os.O_CREAT, 0o644))
    except FileExistsError:
        pass


def _anchor(wanted: Wanted) -> str:
    """Find the directory a claim's markers and registration hang from.

    Args:
        wanted: A path or pattern claim.

    Returns:
        The path itself, or a pattern's literal directory.
    """
    return wanted.text if wanted.kind == Kind.PATH else literal_directory(wanted.text)


def _publish(layout: Layout, wanted: Wanted) -> None:
    """Make the markers, and for a pattern the registration, that let other claimers find a claim.

    Args:
        layout: The project's `.zest/`.
        wanted: The claim, whose file exists.
    """
    if wanted.kind == Kind.KEY:
        return
    name = _digest(*wanted)
    anchor = _anchor(wanted)
    if wanted.kind == Kind.PATTERN:
        _touch(_registration_dir(layout, anchor), name)
    for directory in ancestors(anchor):
        _touch(_marker_dir(layout, directory), name)


def _unpublish(layout: Layout, wanted: Wanted) -> None:
    """Remove a claim's markers and registration.

    Args:
        layout: The project's `.zest/`.
        wanted: The claim, whose file is already removed.
    """
    if wanted.kind == Kind.KEY:
        return
    name = _digest(*wanted)
    anchor = _anchor(wanted)
    if wanted.kind == Kind.PATTERN:
        _remove(os.path.join(_registration_dir(layout, anchor), name))
    for directory in ancestors(anchor):
        _remove(os.path.join(_marker_dir(layout, directory), name))


def _names(directory: str) -> list[str]:
    """List a directory of markers or registrations.

    Args:
        directory: The directory.

    Returns:
        The names in it; empty when it doesn't exist.
    """
    try:
        return os.listdir(directory)
    except FileNotFoundError:
        return []


class _Found(NamedTuple):
    """A claim file that might exclude a claim."""

    path: str
    record: Record | Unreadable
    wanted: Wanted | None
    """What the claim is on; None when the file is unreadable and only its name is known."""


def _neighbours(layout: Layout, wanted: Wanted) -> Iterator[_Found]:
    """Find the claim files that could exclude a claim, other than its own file.

    These are the plain claims on the directory it starts from and on those above it, the patterns registered at
    those directories, and the claims that have a marker in the directory it starts from.

    Args:
        layout: The project's `.zest/`.
        wanted: The claim.

    Yields:
        Each claim file found, whether or not it excludes the claim.
    """
    if wanted.kind == Kind.KEY:
        return
    anchor = _anchor(wanted)
    up = ancestors(anchor)
    names = [
        os.path.join(layout.claims, f"c-{_digest(Kind.PATH, d)}")
        for d in ([anchor] if wanted.kind == Kind.PATTERN else []) + up
    ]
    for directory in [anchor, *up]:
        names += [os.path.join(layout.claims, f"c-{n}") for n in _names(_registration_dir(layout, directory))]
    names += [os.path.join(layout.claims, f"c-{n}") for n in _names(_marker_dir(layout, anchor))]
    for path in dict.fromkeys(names):
        found = _read(path)
        if found is None:
            continue
        yield _Found(path, found, found.wanted if isinstance(found, Record) else None)


# liveness ---------------------------------------------------------------------------------------------------


def _alive(observer: live.Observer, path: str, found: Record | Unreadable) -> bool:
    """Say whether the holder of a claim file is alive.

    Args:
        observer: Judges holders.
        path: The claim file.
        found: What the file holds.

    Returns:
        For a record, whether its holder is alive. An unreadable file counts as alive until it has stayed the same
        for the timeout.
    """
    if isinstance(found, Record):
        return observer.alive(found.holder.who)
    return not observer.stalled(f"claim:{path}", found.content)


def _holder_of(found: Record | Unreadable) -> Holder:
    """Find the holder a claim file names.

    Args:
        found: What the file holds.

    Returns:
        The holder; `UNKNOWN_HOLDER` for a file that isn't complete.
    """
    return found.holder if isinstance(found, Record) else UNKNOWN_HOLDER


def _identity_of(found: Record | Unreadable) -> str:
    """Find the unique identity that names the take-over markers of a claim file.

    Args:
        found: What the file holds.

    Returns:
        The record's id; for an unreadable file, a digest of its content.
    """
    if isinstance(found, Record):
        return found.id
    return "u" + hashlib.sha256(found.content).hexdigest()[:16]


def _win_take_over(layout: Layout, observer: live.Observer, found: Record | Unreadable) -> bool:
    """Win the right to replace or remove a dead claim, which only one waiter can.

    The marker is named after the claim's identity and a number, and is never removed. When the waiter that
    created marker `n` stops before it has replaced the claim, the claim stays dead, and another waiter that has
    watched the marker for the timeout creates marker `n + 1`.

    Args:
        layout: The project's `.zest/`.
        observer: Judges holders, and times how long a marker has been there.
        found: The dead claim.

    Returns:
        Whether this call created a marker.
    """
    name = _identity_of(found)
    number = 0
    while True:
        marker = os.path.join(layout.claims, f"t-{name}-{number}")
        if _create(marker, b""):
            return True
        if not observer.stalled(f"take-over:{marker}", b""):
            return False
        number += 1


def _previous(layout: Layout, found: Record | Unreadable) -> list[Previous]:
    """Note the heartbeat of a dead holder whose claim is taken over, for the run's fencing check.

    Args:
        layout: The project's `.zest/`.
        found: The dead claim.

    Returns:
        One entry when the holder's run had started; its own heartbeat is the one whose movement shows that it
        still wrote. Empty for a claim that was only held by an invocation, whose heartbeat says nothing about
        writes.
    """
    if not isinstance(found, Record) or not found.holder.started:
        return []
    who = found.holder.who
    return [Previous(who, live.read_beat(layout, who.beat))]


# taking and releasing ---------------------------------------------------------------------------------------


def _undo(layout: Layout, wanted: Wanted, claim_id: str) -> None:
    """Remove a claim, if the file still names this identity, with its markers and registration.

    Args:
        layout: The project's `.zest/`.
        wanted: What is claimed.
        claim_id: The claim's identity.
    """
    path = _claim_file(layout, wanted)
    found = _read(path)
    if isinstance(found, Record) and found.id == claim_id:
        _remove(path)
        _unpublish(layout, wanted)


def _blocker(
    layout: Layout, observer: live.Observer, wanted: Wanted, group: str, previous: list[Previous]
) -> Holder | None:
    """Find the live holder of a claim that excludes one that is being taken.

    A dead holder's claim is removed on the way, by the one waiter that wins its take-over marker; the others see
    it as held until it is gone.

    Args:
        layout: The project's `.zest/`.
        observer: Judges holders.
        wanted: The claim being taken, whose own file and markers exist.
        group: The claim's group. Claims of the same group are the same run's, and don't exclude it.
        previous: Collects the dead holders whose claims were removed.

    Returns:
        The holder of the first claim found that excludes this one and is held; None when none is.
    """
    for neighbour in _neighbours(layout, wanted):
        record = neighbour.record
        if isinstance(record, Record) and (record.group == group or not excludes(wanted, record.wanted)):
            continue
        if _alive(observer, neighbour.path, record) or not _win_take_over(layout, observer, record):
            return _holder_of(record)
        previous.extend(_previous(layout, record))
        _remove(neighbour.path)
        if neighbour.wanted is not None:
            _unpublish(layout, neighbour.wanted)
    return None


def _take_one(layout: Layout, observer: live.Observer, wanted: Wanted, group: str, holder: Holder) -> ClaimRef | Held:
    """Take one claim.

    Creates the claim's file, then its markers, and only then looks for claims that exclude it. A claim file
    that exists already is taken over when its holder is dead.

    Args:
        layout: The project's `.zest/`.
        observer: Judges holders.
        wanted: What to claim.
        group: The group of the run's claims.
        holder: Who is taking the claim.

    Returns:
        The claim; or the holder of the claim that excludes it, with nothing left behind.
    """
    claim_id = uuid.uuid4().hex
    path = _claim_file(layout, wanted)
    data = _encode(wanted, claim_id, group, holder)
    existing: Record | Unreadable | None = None
    while True:
        if _create(path, data):
            break
        existing = _read(path)
        if existing is None:
            continue
        if _alive(observer, path, existing):
            return Held(_holder_of(existing))
        break
    _publish(layout, wanted)
    previous: list[Previous] = []
    blocker = _blocker(layout, observer, wanted, group, previous)
    if blocker is not None:
        if existing is None:
            _undo(layout, wanted, claim_id)
        return Held(blocker)
    if existing is not None:
        if not _win_take_over(layout, observer, existing):
            return Held(_holder_of(existing))
        previous.extend(_previous(layout, existing))
        atomic.write_atomic(path, data)
    return ClaimRef(wanted.kind, wanted.text, claim_id, group, tuple(previous))


def take(layout: Layout, observer: live.Observer, wanted: Sequence[Wanted], holder: Holder) -> Taken | Held:
    """Take every claim a run needs, or none.

    The claims are taken in sorted order. When one is held by someone else, the ones already taken are given back,
    so that no invocation holds one claim while it waits for another and invocations can't wait for each other
    in a circle. A dead holder's claim is taken over (J31).

    Args:
        layout: The project's `.zest/`.
        observer: Judges whether holders are alive.
        wanted: What the run needs to claim.
        holder: Who takes the claims: the invocation, the run, its live log and the invoking process.

    Returns:
        `Taken` with a reference to each claim; or `Held` with the holder that the run has to wait for.
    """
    os.makedirs(layout.claims, exist_ok=True)
    group = secrets.token_hex(8)
    taken: list[ClaimRef] = []
    for each in sorted(set(wanted)):
        outcome = _take_one(layout, observer, each, group, holder)
        if isinstance(outcome, Held):
            release(layout, taken)
            return outcome
        taken.append(outcome)
    return Taken(tuple(taken))


def release(layout: Layout, refs: Sequence[ClaimRef]) -> None:
    """Give claims back.

    A claim whose file names another identity has been taken over, and is left alone.

    Args:
        layout: The project's `.zest/`.
        refs: The claims to release.
    """
    for ref in refs:
        _undo(layout, Wanted(ref.kind, ref.text), ref.id)


def holder_of(layout: Layout, observer: live.Observer, wanted: Sequence[Wanted]) -> Holder | None:
    """Find who holds a claim that excludes what a run needs, without taking anything.

    This is what `--plan` asks. It creates no files, and a dead holder's claim doesn't count, because the
    invocation that runs the work will take it over.

    Args:
        layout: The project's `.zest/`.
        observer: Judges whether holders are alive.
        wanted: What the run needs to claim.

    Returns:
        The first live holder that excludes one of the claims; None when nothing does.
    """
    for each in sorted(set(wanted)):
        own = _claim_file(layout, each)
        found = [_Found(own, record, each)] if (record := _read(own)) is not None else []
        for neighbour in [*found, *_neighbours(layout, each)]:
            record = neighbour.record
            if isinstance(record, Record) and not excludes(each, record.wanted):
                continue
            if _alive(observer, neighbour.path, record):
                return _holder_of(record)
    return None


# the run's side ---------------------------------------------------------------------------------------------


_guards: list[Guard] = []
"""The guards that hold claims in this process, which `abandon` releases when the process is stopped."""


def abandon() -> None:
    """Give back the claims this process holds, for a job that is stopped while it runs.

    The caller has stopped every process the work started first, so what the claims protect isn't being written
    any more.
    """
    while _guards:
        _guards[-1].release()


class Guard:
    """The claims of a run while it runs: the run's heartbeat, and the checks that the claims are still its own.

    The job that runs the work creates it from the claims the work item carries. `adopt` makes the claims name
    the job and its heartbeat, `lost` says whether any was taken over, and `release` gives them back.
    """

    def __init__(self, layout: Layout, refs: Sequence[ClaimRef], invocation: str, run: str) -> None:
        """Prepare to guard the claims of a run.

        Args:
            layout: The project's `.zest/`.
            refs: The claims the work item carries.
            invocation: The id of the invocation the run belongs to.
            run: The run's id.
        """
        self.layout = layout
        self.refs = tuple(refs)
        self.invocation = invocation
        self.run = run
        self._beat_name = f"{invocation}.{run}"
        self._beat_path = ""
        self._heartbeat: live.Heartbeat | None = None
        self.lost = False

    def adopt(self, on_lost: Callable[[], None]) -> bool:
        """Make the claims name this process and the run's own heartbeat, and start the heartbeat.

        Does nothing to a claim that was taken over, and doesn't start the heartbeat then.

        Args:
            on_lost: Called on the heartbeat's thread when a check finds that a claim was taken over. It should
                stop what the run started.

        Returns:
            Whether every claim is still the run's.
        """
        if not self.check():
            self.lost = True
            return False
        self._beat_path = live.register(self.layout, self._beat_name)
        who = live.identity(self._beat_name)
        for ref in self.refs:
            path = _claim_file(self.layout, Wanted(ref.kind, ref.text))
            found = _read(path)
            if not isinstance(found, Record) or found.id != ref.id:
                self.lost = True
                live.unregister(self._beat_path)
                return False
            holder = found.holder._replace(who=who)
            atomic.write_atomic(path, _encode(found.wanted, ref.id, ref.group, holder))

        def watch() -> None:
            """Check the claims on the heartbeat's thread, and call `on_lost` once when one was taken over."""
            if not self.lost and not self.check():
                self.lost = True
                on_lost()

        self._heartbeat = live.Heartbeat(self._beat_path, watch)
        self._heartbeat.start()
        _guards.append(self)
        return True

    def check(self) -> bool:
        """Check that every claim still names this run's identity.

        Returns:
            True when each claim file exists and carries the id the work item gave.
        """
        for ref in self.refs:
            found = _read(_claim_file(self.layout, Wanted(ref.kind, ref.text)))
            if not isinstance(found, Record) or found.id != ref.id:
                return False
        return True

    def previous_moved(self) -> bool:
        """Say whether a holder whose claim this run took over has written since.

        Returns:
            True when the heartbeat of a previous run isn't what it was when the claim was taken over. That run may
            have written into the same place, so this run's result can't be trusted.
        """
        return any(live.read_beat(self.layout, p.who.beat) != p.seen for ref in self.refs for p in ref.previous)

    def previous_stopped(self, observer: live.Observer) -> bool:
        """Say whether every previous holder has stopped.

        Args:
            observer: Judges holders.

        Returns:
            True when none of the holders whose claims this run took over is alive.
        """
        return not any(observer.alive(p.who) for ref in self.refs for p in ref.previous)

    def release(self) -> None:
        """Stop the heartbeat, remove it, and give the claims back, except those that were taken over."""
        if self._heartbeat is not None:
            self._heartbeat.stop()
            self._heartbeat = None
            live.unregister(self._beat_path)
        if self in _guards:
            _guards.remove(self)
        release(self.layout, self.refs)
