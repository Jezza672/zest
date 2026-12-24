"""Processes that hammer `zest.state` from several sides at once, and the harness that starts them together.

Each worker is a module-level function, so that a spawned process can import it. Every worker takes the shared
`Crew` first and then its own arguments, and returns a value that the test reads. A worker that raises makes the
test fail with the worker's traceback.
"""

import json
import multiprocessing
import os
import pickle
import queue
import random
import time
import traceback
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

import faulty_fs

from zest.state import atomic, claims, entries, fileindex, history, live, manifests
from zest.state.claims import Kind, Taken, Wanted
from zest.state.entries import FileKind, NewEntry, OutFile, OutLocation
from zest.state.layout import Layout

CONTEXT = multiprocessing.get_context("spawn")

PAYLOAD = 300_000
"""The size of the payloads that writers publish; large enough that a torn write is likely to be seen."""

TASK_ID = "t" * 16
KEY = "ab" * 16


class Crew(NamedTuple):
    """What the processes of one test share."""

    barrier: Any
    """Every process waits here before it starts, so that they all begin together."""
    done: Any
    """Set by the test when the writers have finished, which tells the readers to stop."""


def _entry(target: Callable[..., Any], crew: Crew, index: int, results: Any, args: tuple[Any, ...]) -> None:
    """Run one worker and report what it returned, or why it failed.

    Args:
        target: The worker.
        crew: What the processes share.
        index: The worker's number.
        results: The queue the outcome goes to.
        args: The worker's own arguments.
    """
    try:
        crew.barrier.wait(60)
        results.put((index, "ok", target(crew, index, *args)))
    except BaseException:  # noqa: BLE001 - reported to the test, which fails with it
        results.put((index, "error", traceback.format_exc()))


def run_crew(
    writers: Sequence[tuple[Callable[..., Any], tuple[Any, ...]]],
    readers: Sequence[tuple[Callable[..., Any], tuple[Any, ...]]] = (),
    timeout: float = 90,
) -> tuple[list[Any], list[Any]]:
    """Start writers and readers together, let the readers run until the writers have finished, and collect results.

    Args:
        writers: Each worker with its arguments (after the crew and its index).
        readers: Workers that loop until `crew.done` is set.
        timeout: How long, in seconds, to wait for the processes to report.

    Returns:
        The writers' results and the readers' results, each in the order given.

    Raises:
        AssertionError: A worker failed, or didn't finish within the timeout.
    """
    jobs = [*writers, *readers]
    crew = Crew(CONTEXT.Barrier(len(jobs)), CONTEXT.Event())
    results = CONTEXT.Queue()
    processes = [
        CONTEXT.Process(target=_entry, args=(fn, crew, i, results, args), daemon=True)
        for i, (fn, args) in enumerate(jobs)
    ]
    got: dict[int, Any] = {}
    deadline = time.monotonic() + timeout
    failures: list[str] = []

    def collect(wanted: int) -> None:
        while len([i for i in got if i < wanted]) < wanted:
            try:
                index, status, value = results.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                break
            if status == "error":
                failures.append(value)
            got[index] = value
            if time.monotonic() > deadline:
                break

    try:
        for p in processes:
            p.start()
        collect(len(writers))
        crew.done.set()
        collect(len(jobs))
    finally:
        crew.done.set()
        for p in processes:
            if p.pid is None:  # one that was never started can't be joined
                continue
            p.join(max(0.1, deadline - time.monotonic()))
            if p.is_alive():
                p.kill()
                p.join()
    assert not failures, "\n".join(failures)
    assert len(got) == len(jobs), (
        f"only {len(got)} of {len(jobs)} processes reported within {timeout}s; "
        f"exit codes {[p.exitcode for p in processes]}"
    )
    return [got[i] for i in range(len(writers))], [got[i] for i in range(len(writers), len(jobs))]


def payload(index: int, size: int = PAYLOAD) -> bytes:
    """Make a writer's content: one byte value repeated, which tells a whole payload from a torn one.

    Args:
        index: The writer's number, 0 to 255.
        size: The length in bytes.

    Returns:
        The bytes.
    """
    return bytes([index]) * size


def whole_payload(data: bytes | None, size: int = PAYLOAD) -> int | None:
    """Say which writer's payload some bytes are, if they are one complete payload.

    Args:
        data: What a reader found; None when there was nothing to read.
        size: The payload length writers use.

    Returns:
        The writer's number, or None when the bytes are not exactly one writer's complete payload.
    """
    if data is None or len(data) != size or len(set(data)) != 1:
        return None
    return data[0]


ABSENT = -1
"""What a reader notes when the name it looks at doesn't exist."""


def listing(path: str) -> list[str]:
    """List a directory in order.

    Args:
        path: The directory.

    Returns:
        The names in it, sorted.
    """
    return sorted(os.listdir(path))


def check_reads(seen: Sequence[int | None]) -> None:
    """Check what a reader noted: no read was torn, and once the name existed it never went absent.

    Args:
        seen: What each read of the reader found: `ABSENT`, a writer's number, or None for a name that is there but
            isn't whole.

    Raises:
        AssertionError: A read was torn, or a name that had been seen was absent later.
    """
    assert None not in seen, "a reader found a name that exists but isn't whole"
    present = [i for i, found in enumerate(seen) if found != ABSENT]
    if present:
        assert ABSENT not in seen[present[0] :], "a name that a reader had seen was absent later"


# atomic primitives -----------------------------------------------------------------------------------------


def write_atomic_writer(crew: Crew, index: int, path: str, rounds: int) -> int:
    """Replace a shared file with this writer's payload again and again.

    Args:
        crew: What the processes share.
        index: The writer's number.
        path: The file.
        rounds: How many times to write.

    Returns:
        The writer's number.
    """
    for _ in range(rounds):
        atomic.write_atomic(path, payload(index))
    return index


def file_reader(crew: Crew, index: int, path: str) -> list[int | None]:
    """Read a file over and over until the writers have finished, and note what each read found.

    Args:
        crew: What the processes share.
        index: The reader's number.
        path: The file.

    Returns:
        For each read, the number of the writer whose complete payload it found, `ABSENT` for no file, and None for
        bytes that aren't one complete payload.
    """
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            seen.append(ABSENT)
            continue
        seen.append(whole_payload(data))
    return seen


def create_exclusive_writer(crew: Crew, index: int, path: str) -> bool:
    """Try to create a shared file with this writer's payload.

    Args:
        crew: What the processes share.
        index: The writer's number.
        path: The file.

    Returns:
        Whether this writer created it.
    """
    return atomic.create_exclusive(path, payload(index))


def publish_link_writer(crew: Crew, index: int, source: str, destination: str) -> bool:
    """Try to publish this writer's own file under a shared name by a hard link.

    Args:
        crew: What the processes share.
        index: The writer's number.
        source: A directory for this writer's file.
        destination: The shared name.

    Returns:
        Whether this writer won.
    """
    mine = os.path.join(source, f"file-{index}")
    with open(mine, "wb") as f:
        f.write(payload(index))
    return atomic.publish_link(mine, destination)


def publish_dir_writer(crew: Crew, index: int, source: str, destination: str) -> bool:
    """Try to publish this writer's own directory under a shared name by a rename.

    Args:
        crew: What the processes share.
        index: The writer's number.
        source: A directory for this writer's directory.
        destination: The shared name.

    Returns:
        Whether this writer won.
    """
    mine = os.path.join(source, f"dir-{index}")
    os.mkdir(mine)
    with open(os.path.join(mine, "content"), "wb") as f:
        f.write(payload(index))
    return atomic.publish_dir(mine, destination)


def directory_reader(crew: Crew, index: int, path: str) -> list[int | None]:
    """Look at a published directory over and over, and note whether it is whole.

    Args:
        crew: What the processes share.
        index: The reader's number.
        path: The directory's published name.

    Returns:
        For each look, the number of the writer whose complete payload the directory holds, `ABSENT` for no
        directory, and None for a directory that is incomplete.
    """
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        for attempt in range(2):
            try:
                with open(os.path.join(path, "content"), "rb") as f:
                    seen.append(whole_payload(f.read()))
                break
            except FileNotFoundError:
                if not os.path.isdir(path):
                    seen.append(ABSENT)
                    break
                # The directory appeared after the open failed; look again before judging it incomplete.
                if attempt:
                    seen.append(None)
    return seen


# entries ---------------------------------------------------------------------------------------------------


def new_entry(index: int, source: str | None = None, large: int = 0) -> NewEntry:
    """Make an entry for a fixed task and key, whose value is this writer's payload.

    Args:
        index: The writer's number.
        source: A directory to put a large output file in; None for an entry without outputs.
        large: The size of the large output file, which makes the entry a directory entry.

    Returns:
        What to hand to `entries.store`.
    """
    outputs: tuple[OutLocation, ...] = ()
    if source is not None:
        big = os.path.join(source, f"big-{index}")
        with open(big, "wb") as f:
            f.write(payload(index, large))
        outputs = (OutLocation("/out", (OutFile("big.bin", FileKind.FILE, 0o644, large, source=big),)),)
    return NewEntry(
        "/project/Zestfile.py:task", TASK_ID, KEY, (), b"r" * 32, 0.5, 1.0, None, (), payload(index), (), {}, outputs
    )


def entry_writer(crew: Crew, index: int, root: str, source: str | None, large: int, replace: bool) -> tuple[int, bool]:
    """Store the shared entry with this writer's payload.

    Args:
        crew: What the processes share.
        index: The writer's number.
        root: The project root.
        source: A directory for a large output file, or None.
        large: The size of the large output file.
        replace: Replace an entry that is there.

    Returns:
        The writer's number and whether its entry was published.
    """
    stored = entries.store(Layout(root), new_entry(index, source, large), replace)
    return index, stored.published


def entry_reader(crew: Crew, index: int, root: str, large: int) -> list[int | None]:
    """Read the shared entry over and over until the writers have finished, and note what each read found.

    Args:
        crew: What the processes share.
        index: The reader's number.
        root: The project root.
        large: The size of the large output file of a directory entry; 0 for none.

    Returns:
        For each read, the number of the writer whose complete entry it found, `ABSENT` for no entry, and None for an
        entry that is there but incomplete, unreadable or a mix of two writers.
    """
    layout = Layout(root)
    path = entries.entry_path(layout, TASK_ID, KEY)
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        found = entries.read(layout, TASK_ID, KEY)
        if found is None:
            # The name may have appeared after the read; only an entry that is there and still unreadable is torn.
            if not os.path.exists(path):
                seen.append(ABSENT)
                continue
            found = entries.read(layout, TASK_ID, KEY)
            if found is None:
                seen.append(None)
                continue
        who = whole_payload(found.value or b"")
        if who is not None and large:
            with open(entries.large_path(found, 0), "rb") as f:
                who = who if whole_payload(f.read(), large) == who else None
        seen.append(who if found.header.key == KEY else None)
    return seen


def replaced_directory_entry_reader(crew: Crew, index: int, root: str, large: int) -> list[int | None]:
    """Read a directory entry that writers replace, noting whether what it reads is one writer's whole entry.

    A directory entry is replaced by moving the old one to `trash/` and then publishing the new one, so the name is
    briefly absent, and an entry that is being moved away can vanish under a reader. Both are noted as `ABSENT`.
    The value and the large file are read one after the other, so they can come from two writers' entries when the
    entry is replaced between the reads; each of them has to be one writer's whole payload.

    Args:
        crew: What the processes share.
        index: The reader's number.
        root: The project root.
        large: The size of the large output file of the entry.

    Returns:
        For each read, the number of the writer whose complete entry it found, `ABSENT` for no entry or one that was
        moved away while it was read, and None for a value or a large file that isn't one writer's whole payload.
    """
    layout = Layout(root)
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        found = entries.read(layout, TASK_ID, KEY)
        if found is None:
            seen.append(ABSENT)
            continue
        who = whole_payload(found.value or b"")
        try:
            with open(entries.large_path(found, 0), "rb") as f:
                big = whole_payload(f.read(), large)
        except FileNotFoundError:
            seen.append(ABSENT)
            continue
        seen.append(who if who is not None and big is not None else None)
    return seen


# manifests, history and the file index ----------------------------------------------------------------------


FILES = 150


def manifest_writer(crew: Crew, index: int, root: str, location: str, rounds: int) -> str:
    """Replace the manifest of a shared location again and again, first as being written, then as complete.

    Args:
        crew: What the processes share.
        index: The writer's number.
        root: The project root.
        location: The output location.
        rounds: How many times to write.

    Returns:
        The identity of the last manifest this writer wrote.
    """
    layout = Layout(root)
    files = {
        f"f{n}": manifests.FileStat(FileKind.FILE, n, index, 0o644, digest=f"{index:02x}" * 4) for n in range(FILES)
    }
    last = ""
    for _ in range(rounds):
        manifests.begin(layout, location, f"run-{index}", "task")
        last = manifests.record(layout, location, f"run-{index}", "task", (), None, files).identity
    return last


def manifest_reader(crew: Crew, index: int, root: str, location: str) -> list[int | None]:
    """Read the raw manifest file of a shared location over and over, and note whether each read was whole.

    Args:
        crew: What the processes share.
        index: The reader's number.
        root: The project root.
        location: The output location.

    Returns:
        For each read, the number of the writer whose complete manifest it found, `ABSENT` for no file, and None
        for a file that is there but isn't one writer's complete manifest.
    """
    path = manifests.path_of(Layout(root), location)
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        try:
            with open(path, "rb") as f:
                raw = json.loads(f.read())
        except FileNotFoundError:
            seen.append(ABSENT)
            continue
        except ValueError:
            seen.append(None)
            continue
        writer = raw["run"].removeprefix("run-")
        files = raw["files"]
        whole = raw["format"] == manifests.FORMAT and (
            (raw["state"] == "being-written" and not files)
            or (len(files) == FILES and {item[2] for item in files.values()} == {int(writer)})
        )
        seen.append(int(writer) if whole else None)
    return seen


def history_record(index: int, task_id: str, assignment: str) -> history.RunRecord:
    """Make a history record for a fixed assignment that names this writer.

    Args:
        index: The writer's number.
        task_id: The task's id.
        assignment: The assignment's digest.

    Returns:
        The record, with a long value so that a torn file is unlikely to parse.
    """
    values = tuple((f"n{n}", f"{index}") for n in range(FILES))
    return history.RunRecord(
        "task", task_id, assignment, values, history.Outcome.OK, float(index), 1.0, None, None, None, None, (), ()
    )


def history_writer(crew: Crew, index: int, root: str, task_id: str, assignment: str, rounds: int) -> int:
    """Replace the history record of a shared assignment again and again.

    Args:
        crew: What the processes share.
        index: The writer's number.
        root: The project root.
        task_id: The task's id.
        assignment: The assignment's digest.
        rounds: How many times to write.

    Returns:
        The writer's number.
    """
    for _ in range(rounds):
        history.write(Layout(root), history_record(index, task_id, assignment))
    return index


def history_reader(crew: Crew, index: int, root: str, task_id: str, assignment: str) -> list[int | None]:
    """Read the shared history file over and over, and note whether each read was a whole record.

    Args:
        crew: What the processes share.
        index: The reader's number.
        root: The project root.
        task_id: The task's id.
        assignment: The assignment's digest.

    Returns:
        For each read, the number of the writer whose complete record it found, `ABSENT` for no file, and None for
        a file that is there but isn't one writer's complete record.
    """
    layout = Layout(root)
    path = history.record_path(layout, task_id, assignment)
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        if not os.path.exists(path):
            seen.append(ABSENT)
            continue
        found = history.read(layout, task_id, assignment)
        whole = found is not None and found == history_record(int(found.started), task_id, assignment)
        seen.append(int(found.started) if found is not None and whole else None)
    return seen


def listing_writer(crew: Crew, index: int, root: str, digest: str) -> int:
    """Store the same listing as every other writer.

    Args:
        crew: What the processes share.
        index: The writer's number.
        root: The project root.
        digest: The listing's digest.

    Returns:
        The writer's number.
    """
    history.store_listing(Layout(root), digest, payload(7))
    return index


def index_writer(crew: Crew, index: int, root: str, directory: str, count: int) -> dict[str, tuple[int, ...]]:
    """Hash some files into a file index and save it after each one, at the same time as the other writers.

    Args:
        crew: What the processes share.
        index: The writer's number.
        root: The project root.
        directory: Where this writer's files are.
        count: How many files to hash.

    Returns:
        The path of each file and the stat the index recorded for it.
    """
    layout = Layout(root)
    memo = fileindex.FileIndex(layout)
    recorded: dict[str, tuple[int, ...]] = {}
    for n in range(count):
        path = os.path.join(directory, f"w{index}-{n}")
        with open(path, "wb") as f:
            f.write(payload(index, 1000 + n))
        info = os.stat(path)
        memo.digest(path, info)
        recorded[path] = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev)
        memo.save()
    return recorded


def index_reader(crew: Crew, index: int, root: str) -> list[int | None]:
    """Parse the raw file index over and over until the writers have finished, and note whether each read was whole.

    Args:
        crew: What the processes share.
        index: The reader's number.
        root: The project root.

    Returns:
        For each read, `ABSENT` for no file, the number of records for a file that parses with the current format,
        and None for a file that is there but doesn't.
    """
    path = fileindex.FileIndex(Layout(root)).path
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        try:
            with open(path, "rb") as f:
                raw = pickle.load(f)
        except FileNotFoundError:
            seen.append(ABSENT)
            continue
        except Exception:  # noqa: BLE001 - any failure to parse means the file wasn't whole
            seen.append(None)
            continue
        seen.append(len(raw["files"]) if raw.get("format") == fileindex.FORMAT else None)
    return seen


def listing_reader(crew: Crew, index: int, root: str, digest: str) -> list[int | None]:
    """Read the raw stored listing over and over until the writers have finished, and note whether each read was whole.

    Args:
        crew: What the processes share.
        index: The reader's number.
        root: The project root.
        digest: The listing's digest.

    Returns:
        For each read, `ABSENT` for no file, the number 7 for the content every writer stores, and None for a file
        with other bytes.
    """
    path = history.listing_path(Layout(root), digest)
    seen: list[int | None] = []
    while not crew.done.is_set() or not seen:
        try:
            with open(path, "rb") as f:
                seen.append(whole_payload(f.read()))
        except FileNotFoundError:
            seen.append(ABSENT)
    return seen


# claims ----------------------------------------------------------------------------------------------------


POOL: tuple[Wanted, ...] = (
    Wanted(Kind.PATH, "/p"),
    Wanted(Kind.PATH, "/p/a"),
    Wanted(Kind.PATH, "/p/a/b"),
    Wanted(Kind.PATH, "/p/a/b/c"),
    Wanted(Kind.PATH, "/p/d"),
    Wanted(Kind.PATH, "/p/e/f"),
    Wanted(Kind.PATH, "/p/e/g"),
    Wanted(Kind.PATTERN, "/p/a/**/*.sv"),
    Wanted(Kind.PATTERN, "/p/e/*.sv"),
    Wanted(Kind.PATTERN, "/p/h/*.md"),
    Wanted(Kind.PATH, "/p/h/readme.md"),
)
"""Paths and patterns that nest, overlap and stay apart, from which the claimers pick random sets."""

EXCLUDING: frozenset[tuple[int, int]] = frozenset(
    [(0, i) for i in range(len(POOL))]  # /p contains every path, and every pattern starts inside it
    + [(1, 2), (1, 3), (2, 3)]  # /p/a, /p/a/b and /p/a/b/c nest
    + [(1, 7), (2, 7), (3, 7)]  # the paths that may hold a file that /p/a/**/*.sv matches
    + [(9, 10)]  # /p/h/readme.md matches /p/h/*.md
    + [(i, i) for i in range(1, len(POOL))]  # the same claim twice
)
"""The pairs of indexes into `POOL` whose claims can't be held at once, smaller index first.

Written out by hand from the exclusion rules in the wiki (Architecture §6, *Claims*), so that the test doesn't judge
`claims.excludes` by itself. `/p/d`, `/p/e/f` and `/p/e/g` exclude nothing but `/p`, and the three patterns start in
directories that don't nest, so no two patterns exclude each other.
"""


def excluding(first: Wanted, second: Wanted) -> bool:
    """Say whether two claims from `POOL` can't be held at once, by `EXCLUDING`.

    Args:
        first: A claim from `POOL`.
        second: Another.

    Returns:
        Whether the pair is in the table.
    """
    low, high = sorted((POOL.index(first), POOL.index(second)))
    return (low, high) in EXCLUDING


def claimer(crew: Crew, index: int, root: str, ledger: str, seed: int, rounds: int, deadline: float) -> dict[str, Any]:
    """Take random sets of claims, hold each briefly, and note any other holder whose claims overlap.

    A holder writes a ledger file naming its claims once it holds them, and removes it before it gives them back.
    Two holders whose claims exclude each other would both have ledger files at some moment, and whichever writes
    its file second finds the other's.

    Args:
        crew: What the processes share.
        index: The claimer's number.
        root: The project root.
        ledger: A directory for the ledger files.
        seed: The random seed; the claimer's number is added to it.
        rounds: How many sets to take.
        deadline: When to give up, as a `time.monotonic()` value that is valid in every process.

    Returns:
        The number of sets taken, the number of times it had to wait, and the overlaps it found, each as the
        two sets of claims.
    """
    layout = Layout(root)
    chance = random.Random(seed + index)
    observer = live.Observer(layout)
    me = f"inv-{index}"
    taken_sets = 0
    waits = 0
    overlaps: list[Any] = []
    for number in range(rounds):
        wanted = chance.sample(POOL, chance.randint(1, 3))
        holder = claims.Holder(me, f"run-{number}", "/log", (), live.identity(me))
        while True:
            outcome = claims.take(layout, observer, wanted, holder)
            if isinstance(outcome, Taken):
                break
            waits += 1
            if time.monotonic() > deadline:
                return {"taken": taken_sets, "waits": waits, "overlaps": overlaps, "gave_up": True}
            time.sleep(chance.uniform(0.001, 0.01))
        mine = os.path.join(ledger, f"{me}-{number}")
        with open(mine + ".tmp", "wb") as f:
            f.write(pickle.dumps([tuple(w) for w in wanted]))
        os.rename(mine + ".tmp", mine)
        for name in os.listdir(ledger):
            if name.endswith(".tmp") or name == os.path.basename(mine):
                continue
            try:
                with open(os.path.join(ledger, name), "rb") as f:
                    other = [Wanted(*w) for w in pickle.loads(f.read())]
            except FileNotFoundError:
                continue
            if any(excluding(a, b) for a in wanted for b in other):
                overlaps.append(([tuple(w) for w in wanted], [tuple(w) for w in other]))
        time.sleep(chance.uniform(0.0, 0.004))  # the work
        os.unlink(mine)
        claims.release(layout, outcome.refs)
        taken_sets += 1
    return {"taken": taken_sets, "waits": waits, "overlaps": overlaps, "gave_up": False}


# network filesystem faults ---------------------------------------------------------------------------------


def faulty_entry_writer(crew: Crew, index: int, root: str, retransmits: int) -> tuple[int, bool]:
    """Store the shared entry through a filesystem that reports `EEXIST` for links that succeeded.

    Args:
        crew: What the processes share.
        index: The writer's number.
        root: The project root.
        retransmits: How many of this writer's hard links report `EEXIST` after they have been made.

    Returns:
        The writer's number and whether its entry was published.
    """
    faulty = faulty_fs.FaultyFs()
    faulty.retransmit_links(retransmits)
    atomic.fs = faulty  # ty: ignore[invalid-assignment]
    stored = entries.store(Layout(root), new_entry(index))
    return index, stored.published


def other_machine_heartbeat(root: str, name: str, ready: Any) -> None:
    """Write a heartbeat until killed, as a holder on another machine does.

    The caller names this holder with a boot id that isn't this machine's, so that observers can only judge it by
    its heartbeat.

    Args:
        root: The project root.
        name: The heartbeat's name.
        ready: Set once the first heartbeat file exists.
    """
    layout = Layout(root)
    os.makedirs(layout.live, exist_ok=True)
    beat = live.Heartbeat(os.path.join(layout.live, name))
    atomic.write_atomic(beat.path, b"start\n")
    beat.start()
    ready.set()
    while True:
        time.sleep(1)


def claim_taker(crew: Crew, index: int, root: str, rounds: int, gates: Sequence[Any]) -> list[bool]:
    """Try to take over, round by round, the claim that a dead holder left on one path.

    Every process waits at the round's gate first, so that all of them go for the claim at the same moment.

    Args:
        crew: The crew the process belongs to.
        index: The process's number in the crew.
        root: The project directory.
        rounds: The number of claims, each on its own path.
        gates: One barrier per round, shared by the whole crew.

    Returns:
        For each round, whether this process took the claim over.
    """
    layout = Layout(root)
    observer = live.Observer(layout)
    won = []
    for number in range(rounds):
        gates[number].wait(30)
        name = f"inv-{index}-{number}"
        holder = claims.Holder(name, "run", "/log", (), live.identity(name))
        result = claims.take(layout, observer, [claims.Wanted(claims.Kind.PATH, f"/p{number}/x")], holder)
        won.append(isinstance(result, claims.Taken))
    return won
