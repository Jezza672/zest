"""Claims on what runs write, kept as files in `.zest/claims/` (wiki Architecture §6, *Claims*, and J30, J31).

A claim says that an invocation, or a run of it, is about to write a place. Three things can be claimed:

- A **path**: an output directory or a `@creates` path. It excludes claims on the same path, on anything inside
  it and on anything that contains it.
- A **pattern**: the files a `@modifies` task edits, as an absolute glob such as `/proj/rtl/**/*.sv`. It excludes
  a path that might hold a file the pattern matches, and a pattern whose starting directory is inside the
  other's or contains it. Nothing lists the files, so the exclusion is decided from the names alone and errs
  towards excluding.
- A **key**: the cache key of a cached run that writes nothing, so that two invocations don't both run it.

The files in `claims/` are:

- `c-<digest>`: the claim itself, created with an exclusive create. It names the holder: the invocation, the run,
  the process and the heartbeat that shows it is alive.
- `m-<digest of a directory>/<digest of a claim>-<claim id>`: a marker, which says that this claim is somewhere
  below the directory. A claim makes one under each directory above the path it claims, or above a pattern's
  literal directory. The claim id is in the name so that the next holder of the same path doesn't share the
  names, and releasing one holder's claim can't remove the other's markers.
- `p-<digest of a directory>/<digest of a claim>-<claim id>`: a pattern registered at its literal directory, the
  part of the pattern before the first wildcard. A claim that could fall under the pattern finds it by looking
  here for each directory on its way up.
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
from contextlib import suppress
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
    task: str = ""
    """The id of the run's task, so that a waiting run can tell whether it is the same task."""
    shared: bool = False
    """Whether a waiting run of the same task uses the holder's result. False for a run that isn't cached, is
    `@always` or interactive, or that `--rerun` names: those run again after the holder."""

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
    previous: tuple[Previous, ...] = ()
    """The dead holders whose claims were taken over and given back again. The run passes them to its next `take`,
    so that the check that a dead holder stopped writing isn't lost."""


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


def claim_file(layout: Layout, wanted: Wanted) -> str:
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
                "task": holder.task,
                "shared": holder.shared,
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
    holder = Holder(held["invocation"], held["run"], held["log"], values, who, held["task"], held["shared"])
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
    except OSError:
        # A claim that can't be written completely is taken back, so that it doesn't count as held and alive.
        os.close(fd)
        _remove(path)
        raise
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
    while True:
        os.makedirs(directory, exist_ok=True)
        try:
            os.close(os.open(os.path.join(directory, name), os.O_WRONLY | os.O_CREAT, 0o644))
        except FileNotFoundError:
            continue  # the sweep removed the empty directory between the two calls
        return


def _anchor(wanted: Wanted) -> str:
    """Find the directory a claim's markers and registration hang from.

    Args:
        wanted: A path or pattern claim.

    Returns:
        The path itself, or a pattern's literal directory.
    """
    return wanted.text if wanted.kind == Kind.PATH else literal_directory(wanted.text)


def _entry(wanted: Wanted, claim_id: str) -> str:
    """Name a claim's marker or registration.

    Args:
        wanted: What is claimed.
        claim_id: The claim's unique identity.

    Returns:
        The digest of the claimed thing, a dash and the identity. The digest says which claim file to read; the
        identity keeps the entries of one holder apart from the next holder's of the same thing.
    """
    return f"{_digest(*wanted)}-{claim_id}"


def _publish(layout: Layout, wanted: Wanted, claim_id: str) -> None:
    """Make the markers, and for a pattern the registration, that let other claimers find a claim.

    Args:
        layout: The project's `.zest/`.
        wanted: The claim, whose file exists.
        claim_id: The claim's unique identity.
    """
    if wanted.kind == Kind.KEY:
        return
    name = _entry(wanted, claim_id)
    anchor = _anchor(wanted)
    if wanted.kind == Kind.PATTERN:
        _touch(_registration_dir(layout, anchor), name)
    for directory in ancestors(anchor):
        _touch(_marker_dir(layout, directory), name)


def _unpublish(layout: Layout, wanted: Wanted, claim_id: str) -> None:
    """Remove a claim's markers and registration.

    Args:
        layout: The project's `.zest/`.
        wanted: The claim.
        claim_id: The claim's unique identity.
    """
    if wanted.kind == Kind.KEY:
        return
    name = _entry(wanted, claim_id)
    anchor = _anchor(wanted)
    if wanted.kind == Kind.PATTERN:
        _remove(os.path.join(_registration_dir(layout, anchor), name))
    for directory in ancestors(anchor):
        _remove(os.path.join(_marker_dir(layout, directory), name))


def _claim_names(directory: str) -> list[str]:
    """List the claim files that a directory of markers or registrations points at.

    Args:
        directory: The directory.

    Returns:
        The digest part of each name in it, which names a claim file; empty when it doesn't exist.
    """
    try:
        return [name.partition("-")[0] for name in os.listdir(directory)]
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
    those directories, and the claims that have a marker in the directory it starts from. The claim's own file
    isn't one of them.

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
        names += [os.path.join(layout.claims, f"c-{n}") for n in _claim_names(_registration_dir(layout, directory))]
    names += [os.path.join(layout.claims, f"c-{n}") for n in _claim_names(_marker_dir(layout, anchor))]
    own = claim_file(layout, wanted)
    for path in dict.fromkeys(names):
        if path == own:
            continue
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


def _identity_of(found: Record | Unreadable, path: str) -> str:
    """Find the unique identity that names the take-over markers of a claim file.

    Args:
        found: What the file holds.
        path: The claim file.

    Returns:
        The record's id. For an unreadable file, a digest of its content, its name, its inode and its
        modification time, so that two empty files of different claims don't share an identity.
    """
    if isinstance(found, Record):
        return found.id
    try:
        status = os.stat(path)
        file_id = f"{status.st_ino}:{status.st_mtime_ns}"
    except FileNotFoundError:
        file_id = ""
    text = b"\0".join([found.content, os.path.basename(path).encode(), file_id.encode()])
    return "u" + hashlib.sha256(text).hexdigest()[:16]


def _win_take_over(layout: Layout, observer: live.Observer, found: Record | Unreadable, path: str) -> bool:
    """Win the right to replace or remove a dead claim, which only one waiter can.

    The marker is named after the claim's identity and a number, and is never removed. When the waiter that
    created marker `n` stops before it has replaced the claim, the claim stays dead, and another waiter that has
    watched the marker for the timeout creates marker `n + 1`.

    Args:
        layout: The project's `.zest/`.
        observer: Judges holders, and times how long a marker has been there.
        found: The dead claim.
        path: The claim file.

    Returns:
        Whether this call created a marker.
    """
    name = _identity_of(found, path)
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


def _undo(layout: Layout, wanted: Wanted, claim_id: str, unstarted_only: bool = False) -> None:
    """Remove a claim, if the file still names this identity, with its markers and registration.

    The markers go first, so that the next holder of the same thing, who can only start once the file is gone,
    never has its markers removed by this call.

    Args:
        layout: The project's `.zest/`.
        wanted: What is claimed.
        claim_id: The claim's identity.
        unstarted_only: Leave the claim alone when its holder is a run that has started.
    """
    path = claim_file(layout, wanted)
    found = _read(path)
    if isinstance(found, Record) and found.id == claim_id and not (unstarted_only and found.holder.started):
        _unpublish(layout, wanted, claim_id)
        _remove(path)


def _withdraw(layout: Layout, wanted: Wanted, claim_id: str, created: bool) -> None:
    """Take back the markers of a claim that is being given up, and its file when this call created it.

    Args:
        layout: The project's `.zest/`.
        wanted: What was being claimed.
        claim_id: The identity the claim was made with.
        created: Whether the claim file was created by this attempt. A file that was already there, held by a
            dead holder, stays.
    """
    if created:
        _undo(layout, wanted, claim_id)
    else:
        _unpublish(layout, wanted, claim_id)


def _blocker(
    layout: Layout, observer: live.Observer, wanted: Wanted, group: str, previous: list[Previous]
) -> Holder | None:
    """Find the live holder of a claim that excludes one that is being taken.

    A dead holder's claim is removed on the way, by the one waiter that wins its take-over marker; the others see
    it as held until it is gone. A claim that was replaced after it was judged dead is a new claim, and is left
    alone.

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
        if _alive(observer, neighbour.path, record) or not _win_take_over(layout, observer, record, neighbour.path):
            return _holder_of(record)
        now = _read(neighbour.path)
        if now is None:
            continue
        if _identity_of(now, neighbour.path) != _identity_of(record, neighbour.path):
            return _holder_of(now)
        previous.extend(_previous(layout, record))
        if isinstance(record, Record):
            _unpublish(layout, record.wanted, record.id)
        _remove(neighbour.path)
    return None


def _settle(
    layout: Layout,
    observer: live.Observer,
    wanted: Wanted,
    group: str,
    claim_id: str,
    data: bytes,
    existing: Record | Unreadable | None,
    previous: list[Previous],
) -> ClaimRef | Held:
    """Finish taking a claim whose file was created, or exists with a dead holder.

    Makes the claim's markers, and only then looks for claims that exclude it. When the file belongs to a dead
    holder, replaces it once this call has won the take-over.

    Args:
        layout: The project's `.zest/`.
        observer: Judges holders.
        wanted: What to claim.
        group: The group of the run's claims.
        claim_id: The identity of the new claim.
        data: The claim file's content.
        existing: What the claim file held when it wasn't free; None when this call created it.
        previous: Collects the dead holders whose claims were taken over.

    Returns:
        The claim; or the holder that excludes it, with nothing left behind.

    Raises:
        OSError: A file can't be made or removed.
    """
    path = claim_file(layout, wanted)
    _publish(layout, wanted, claim_id)
    blocker = _blocker(layout, observer, wanted, group, previous)
    if blocker is not None:
        _withdraw(layout, wanted, claim_id, existing is None)
        return Held(blocker, tuple(previous))
    if existing is not None:
        if not _win_take_over(layout, observer, existing, path):
            _withdraw(layout, wanted, claim_id, False)
            return Held(_holder_of(existing), tuple(previous))
        now = _read(path)
        if now is None or _identity_of(now, path) != _identity_of(existing, path):
            # The holder released it, or another waiter replaced it, after it was judged dead.
            _withdraw(layout, wanted, claim_id, False)
            return Held(_holder_of(existing if now is None else now), tuple(previous))
        previous.extend(_previous(layout, existing))
        if isinstance(existing, Record):
            _unpublish(layout, existing.wanted, existing.id)
        atomic.write_atomic(path, data)
    return ClaimRef(wanted.kind, wanted.text, claim_id, group, tuple(previous))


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

    Raises:
        OSError: A file can't be made or removed. What this call made is removed first.
    """
    claim_id = uuid.uuid4().hex
    path = claim_file(layout, wanted)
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
    previous: list[Previous] = []
    try:
        return _settle(layout, observer, wanted, group, claim_id, data, existing, previous)
    except OSError:
        with suppress(OSError):  # the error being raised is the one the caller needs to see
            _withdraw(layout, wanted, claim_id, existing is None)
        raise


def take(
    layout: Layout,
    observer: live.Observer,
    wanted: Sequence[Wanted],
    holder: Holder,
    previous: Sequence[Previous] = (),
) -> Taken | Held:
    """Take every claim a run needs, or none.

    The claims are taken in sorted order. When one is held by someone else, the ones already taken are given back,
    so that no invocation holds one claim while it waits for another and invocations can't wait for each other
    in a circle. A dead holder's claim is taken over (J31).

    Args:
        layout: The project's `.zest/`.
        observer: Judges whether holders are alive.
        wanted: What the run needs to claim.
        holder: Who takes the claims: the invocation, the run, its live log and the invoking process.
        previous: The dead holders an earlier attempt of this run took claims over from, which `Held` returned.

    Returns:
        `Taken` with a reference to each claim; or `Held` with the holder that the run has to wait for, and the
        dead holders whose claims were taken over on the way.

    Raises:
        OSError: A file can't be made or removed. The claims taken so far are given back first.
    """
    os.makedirs(layout.claims, exist_ok=True)
    group = secrets.token_hex(8)
    taken: list[ClaimRef] = []
    try:
        for each in sorted(set(wanted)):
            outcome = _take_one(layout, observer, each, group, holder)
            if isinstance(outcome, Held):
                noted = (*previous, *(p for ref in taken for p in ref.previous), *outcome.previous)
                release(layout, taken)
                return Held(outcome.holder, noted)
            taken.append(outcome)
    except OSError:
        with suppress(OSError):  # the error being raised is the one the caller needs to see
            release(layout, taken)
        raise
    if previous and taken:
        taken[0] = taken[0]._replace(previous=(*previous, *taken[0].previous))
    return Taken(tuple(taken))


def release(layout: Layout, refs: Sequence[ClaimRef], unstarted_only: bool = False) -> None:
    """Give claims back.

    A claim whose file names another identity has been taken over, and is left alone.

    Args:
        layout: The project's `.zest/`.
        refs: The claims to release.
        unstarted_only: Release only the claims whose holder is still the invocation, because no job has made
            them its own. A farm job that ended without a result may still be running with the others.

    Raises:
        OSError: A claim can't be released. The others are released first, and the first error is raised.
    """
    failure: OSError | None = None
    for ref in refs:
        try:
            _undo(layout, Wanted(ref.kind, ref.text), ref.id, unstarted_only)
        except OSError as e:
            failure = failure or e
    if failure is not None:
        raise failure


def taken_over(layout: Layout, refs: Sequence[ClaimRef]) -> bool:
    """Say whether another run has replaced any of the claims.

    Args:
        layout: The project's `.zest/`.
        refs: The claims a run made.

    Returns:
        True when a claim file exists and names another identity than the one in its reference. The run that took
        it over is watching this run's heartbeat to see whether the run kept writing, so the heartbeat stays.
    """
    for ref in refs:
        found = _read(claim_file(layout, Wanted(ref.kind, ref.text)))
        if isinstance(found, Record) and found.id != ref.id:
            return True
    return False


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
        own = claim_file(layout, each)
        found = [_Found(own, record, each)] if (record := _read(own)) is not None else []
        for neighbour in [*found, *_neighbours(layout, each)]:
            record = neighbour.record
            if isinstance(record, Record) and not excludes(each, record.wanted):
                continue
            if _alive(observer, neighbour.path, record):
                return _holder_of(record)
    return None


# sweeping ---------------------------------------------------------------------------------------------------


def sweep(layout: Layout, observer: live.Observer, limit: int, older_than: float) -> int:
    """Remove the claims of holders known to have stopped, and the markers that no claim needs.

    A holder on this machine is known to have stopped when its process is gone. A holder elsewhere is known to have
    stopped only when its heartbeat file was last written before `older_than`; a claim whose heartbeat is newer is
    left for the waiter that takes it over, which also checks whether the old holder wrote anything (J31).

    A dead claim is removed the way a waiter takes it over: this call first wins the take-over marker, so a
    waiter and the sweep can't both replace it. A claim whose holder may be alive, and one whose file isn't
    complete yet, stay. A marker or registration whose claim file is gone, and a take-over marker, are removed
    when they were last written before `older_than`.

    Args:
        layout: The project's `.zest/`.
        observer: Judges whether holders are alive.
        limit: How many files to remove at most.
        older_than: The time, in seconds since the epoch, before which a marker, or the heartbeat of a holder on
            another machine, must have been written for it to be removed. A claimer that is making a claim writes its
            markers just after its file.

    Returns:
        How many files were removed, markers included.
    """
    removed = 0
    try:
        names = sorted(os.listdir(layout.claims))
    except FileNotFoundError:
        return removed
    for name in names:
        if removed >= limit:
            break
        path = os.path.join(layout.claims, name)
        if ".tmp-" in name:
            continue
        if name.startswith("c-"):
            found = _read(path)
            if isinstance(found, Record) and observer.stopped(found.holder.who, older_than):
                removed += _remove_dead(layout, observer, found, path)
        elif name.startswith("t-"):
            removed += _remove_old(path, older_than)
        elif name.startswith(("m-", "p-")):
            removed += _sweep_markers(layout, path, older_than, limit - removed)
    return removed


def _remove_dead(layout: Layout, observer: live.Observer, found: Record, path: str) -> int:
    """Remove a claim whose holder is dead, if this call wins the right to.

    Args:
        layout: The project's `.zest/`.
        observer: Judges holders, and times how long a take-over marker has been there.
        found: The dead claim, as it was read.
        path: The claim file.

    Returns:
        1 when the claim was removed; 0 when another call won the take-over, or the claim was replaced or
        released in the meantime.
    """
    if not _win_take_over(layout, observer, found, path):
        return 0
    now = _read(path)
    if not isinstance(now, Record) or now.id != found.id:
        return 0
    _unpublish(layout, found.wanted, found.id)
    _remove(path)
    return 1


def _remove_old(path: str, older_than: float) -> int:
    """Remove a file that was last written before a time.

    Args:
        path: The file.
        older_than: The time, in seconds since the epoch.

    Returns:
        1 when the file was removed; 0 when it is newer or already gone.
    """
    try:
        if os.stat(path).st_mtime >= older_than:
            return 0
        os.unlink(path)
    except FileNotFoundError:
        return 0
    return 1


def _sweep_markers(layout: Layout, directory: str, older_than: float, limit: int) -> int:
    """Remove the markers in a directory of markers or registrations whose claim file is gone.

    Args:
        layout: The project's `.zest/`.
        directory: A directory of markers or registrations.
        older_than: Only markers last written before this time, in seconds since the epoch, are removed.
        limit: How many markers to remove at most.

    Returns:
        How many were removed. A directory that has been empty since before `older_than` is removed too, without counting.
    """
    removed = 0
    for digest in sorted(set(_claim_names(directory))):
        if removed >= limit:
            break
        if os.path.exists(os.path.join(layout.claims, f"c-{digest}")):
            continue
        for name in os.listdir(directory):
            if name.partition("-")[0] == digest:
                removed += _remove_old(os.path.join(directory, name), older_than)
    with suppress(OSError):
        # Not removed while it is non-empty, or while a claimer that has just made it may be about to put a marker in it.
        if os.stat(directory).st_mtime < older_than:
            os.rmdir(directory)
    return removed


# the run's side ---------------------------------------------------------------------------------------------


_adopted: list[Adopted] = []
"""The adopted claims of this process, which `abandon` releases when the process is stopped."""


def abandon() -> None:
    """Give back the claims this process holds, for a job that is stopped while it runs.

    The caller has stopped every process the work started first, so what the claims protect isn't being written
    any more.
    """
    while _adopted:
        _adopted[-1].release()


class Guard:
    """The claims a work item carries, and the checks that they are still the run's own.

    The job that runs the work creates it from the item. `adopt` makes the claims name the job and its
    heartbeat, `check` says whether any was taken over, and the fencing methods say whether a dead holder that a
    claim was taken over from may have written.
    """

    def __init__(self, layout: Layout, refs: Sequence[ClaimRef], invocation: str, run_id: str) -> None:
        """Prepare to guard the claims of a run.

        Args:
            layout: The project's `.zest/`.
            refs: The claims the work item carries.
            invocation: The id of the invocation the run belongs to.
            run_id: The run's id.
        """
        self.layout = layout
        self.refs = tuple(refs)
        self.invocation = invocation
        self.run_id = run_id
        self.lost = False
        """Whether a claim was found to be taken over. Once set it stays set."""

    def adopt(self, on_lost: Callable[[], None]) -> Adopted | None:
        """Make the claims name this process and the run's own heartbeat, and start the heartbeat.

        Does nothing to a claim that was taken over, and doesn't start the heartbeat then.

        Args:
            on_lost: Called on the heartbeat's thread at every beat after a check finds that a claim was taken
                over. It should stop what the run started.

        Returns:
            The adopted claims, which `Adopted.release` gives back. None when a claim was taken over, or can't be
            read or rewritten, so the run isn't known to hold all of them.
        """
        name = f"{self.invocation}.{self.run_id}"
        try:
            beat_path = live.register(self.layout, name)
        except OSError:
            return None
        try:
            who = live.identity(name)
            for ref in self.refs:
                path = claim_file(self.layout, Wanted(ref.kind, ref.text))
                found = _read(path)
                if not isinstance(found, Record) or found.id != ref.id:
                    self.lost = True
                    live.unregister(beat_path)
                    return None
                atomic.write_atomic(path, _encode(found.wanted, ref.id, ref.group, found.holder._replace(who=who)))
            adopted = Adopted(self, beat_path, on_lost)
        except OSError:
            live.unregister(beat_path)
            return None
        _adopted.append(adopted)
        return adopted

    def check(self) -> bool:
        """Check that every claim still names this run's identity.

        Returns:
            True when each claim file exists and carries the id the work item gave.

        Raises:
            OSError: A claim file can't be read, so the answer isn't known.
        """
        for ref in self.refs:
            found = _read(claim_file(self.layout, Wanted(ref.kind, ref.text)))
            if not isinstance(found, Record) or found.id != ref.id:
                return False
        return True

    def previous_moved(self) -> bool:
        """Say whether a holder whose claim this run took over has written since.

        Returns:
            True when the heartbeat of a previous run isn't what it was when the claim was taken over. That run may
            have written into the same place, so this run's result can't be trusted.
        """
        try:
            return any(live.read_beat(self.layout, p.who.beat) != p.seen for ref in self.refs for p in ref.previous)
        except OSError:
            return True

    def previous_stopped(self, observer: live.Observer) -> bool:
        """Say whether every previous holder has stopped.

        Args:
            observer: Judges holders.

        Returns:
            True when none of the holders whose claims this run took over is alive.
        """
        return not any(observer.alive(p.who) for ref in self.refs for p in ref.previous)


class Adopted:
    """Claims that name this job and the run's own heartbeat, kept alive until they are released."""

    def __init__(self, guard: Guard, beat_path: str, on_lost: Callable[[], None]) -> None:
        """Start the run's heartbeat, which checks the claims at every beat.

        Args:
            guard: The claims.
            beat_path: The run's heartbeat file, which `live.register` made.
            on_lost: Called at every beat after a check finds that a claim was taken over.
        """
        self.guard = guard
        self._beat_path = beat_path
        self._on_lost = on_lost
        self._heartbeat = live.Heartbeat(beat_path, self._watch)
        self._heartbeat.start()

    def _watch(self) -> None:
        """Check the claims on the heartbeat's thread, and call `on_lost` at every beat once one was taken over.

        A beat at which the claims can't be read is skipped: whether they are held isn't known.
        """
        if not self.guard.lost:
            try:
                self.guard.lost = not self.guard.check()
            except OSError:
                return
        if self.guard.lost:
            self._on_lost()

    def release(self) -> None:
        """Stop the heartbeat, remove it, and give the claims back, except those that were taken over.

        A claim that can't be given back stays until this process ends, which a waiter then sees as the holder
        being gone.
        """
        self._heartbeat.stop()
        with suppress(OSError):
            live.unregister(self._beat_path)
        with suppress(ValueError):
            _adopted.remove(self)
        with suppress(OSError):
            release(self.guard.layout, self.guard.refs)
