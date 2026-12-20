"""What `--what` and `--why` read from `.zest/`: manifests found from a path, and history records."""

import os

import pytest

from zest.state import history, manifests
from zest.state.layout import create_root


@pytest.fixture
def layout(tmp_path):
    return create_root(str(tmp_path / "project"))


def record(**kw: object) -> history.RunRecord:
    base: dict = dict(  # noqa: C408
        task="/z/Zestfile.py:t",
        task_id="tid",
        assignment="asg",
        values=(("w", "8"),),
        outcome=history.Outcome.OK,
        started=1.0,
        duration=2.0,
        key="ab",
        components={"code": "cd"},
        log="inv-1",
        entry="tid/ab",
        listings=(),
        snapshots=(),
    )
    base.update(kw)
    return history.RunRecord(**base)  # type: ignore[invalid-argument-type]


def make_location(layout, name: str, files: dict[str, str]) -> str:
    location = os.path.join(layout.root, "zest-out", name)
    os.makedirs(location)
    for rel, text in files.items():
        path = os.path.join(location, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
    manifests.finish(layout, location, "run-1", "z:t", (("w", "int", "8"),), entry="tid/ab")
    return location


def test_the_nearest_manifest_is_found_from_the_location_itself(layout):
    location = make_location(layout, "t", {"a.txt": "a"})
    found = manifests.nearest(layout, location)
    assert found is not None and found[0] == location


def test_the_nearest_manifest_is_found_from_a_file_below_the_location(layout):
    location = make_location(layout, "t", {"sub/a.txt": "a"})
    found = manifests.nearest(layout, os.path.join(location, "sub", "a.txt"))
    assert found is not None
    assert found[0] == location and found[1].entry == "tid/ab"


def test_a_path_with_no_manifest_above_it_has_no_location(layout):
    make_location(layout, "t", {"a.txt": "a"})
    assert manifests.nearest(layout, os.path.join(layout.root, "notes.txt")) is None
    assert manifests.nearest(layout, os.path.join(layout.root, "zest-out", "other", "a.txt")) is None


def test_a_manifest_covers_the_location_and_what_it_lists_and_nothing_else(layout):
    location = make_location(layout, "t", {"sub/a.txt": "a"})
    manifest = manifests.read(layout, location)
    assert manifest is not None
    assert manifests.covers(location, manifest, location)
    assert manifests.covers(location, manifest, os.path.join(location, "sub"))
    assert manifests.covers(location, manifest, os.path.join(location, "sub", "a.txt"))
    assert not manifests.covers(location, manifest, os.path.join(location, "sub", "b.txt"))
    assert not manifests.covers(location, manifest, os.path.join(location, "b.txt"))


def test_the_latest_record_of_a_task_is_the_one_written_last(layout):
    assert history.latest(layout, "tid") is None
    history.write(layout, record(assignment="one", key="01"))
    path = history.record_path(layout, "tid", "one")
    os.utime(path, (1_000, 1_000))
    history.write(layout, record(assignment="two", key="02"))
    found = history.latest(layout, "tid")
    assert found is not None and found.key == "02"


def test_the_record_that_stored_an_entry_is_found_by_the_entry(layout):
    history.write(layout, record(assignment="one", entry="tid/01"))
    history.write(layout, record(assignment="two", entry="tid/02", values=(("w", "16"),)))
    found = history.storing(layout, "tid", "tid/02")
    assert found is not None and found.values == (("w", "16"),)
    assert history.storing(layout, "tid", "tid/03") is None
    assert history.storing(layout, "other", "tid/02") is None


def test_a_record_being_written_is_not_the_latest_record_or_the_one_that_stored_an_entry(layout):
    history.write(layout, record(assignment="one", key="01", entry="tid/01"))
    os.utime(history.record_path(layout, "tid", "one"), (1_000, 1_000))
    partial = history.record_path(layout, "tid", "two") + ".tmp-host-1-0-abcd1234"
    with open(partial, "w") as f:
        f.write('{"format": 1')
    found = history.latest(layout, "tid")
    assert found is not None and found.key == "01"
    assert history.storing(layout, "tid", "tid/01") is not None


def test_a_record_that_disappears_while_the_directory_is_read_is_skipped(layout, monkeypatch):
    history.write(layout, record(assignment="one", key="01"))
    real = os.listdir
    monkeypatch.setattr(history.os, "listdir", lambda path: [*real(path), "gone"])
    found = history.latest(layout, "tid")
    assert found is not None and found.key == "01"


def test_a_manifest_names_the_task_that_wrote_the_location(layout):
    location = make_location(layout, "t", {"a.txt": "a"})
    manifest = manifests.read(layout, location)
    assert manifest is not None and manifest.task == "z:t"
    begun = manifests.begin(layout, location, "run-2", "z:u")
    assert begun.task == "z:u"
    done = manifests.record(layout, location, "run-2", "z:u", (), None, {})
    assert manifests.read(layout, location) == done
