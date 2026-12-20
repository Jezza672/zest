"""Manifests and emptying `out` with rescue (wiki Architecture §6, J36)."""

import os
import sys
from pathlib import Path

import pytest

from zest.state import entries, layout, manifests, restore


def _setup(tmp_path):
    root = str(tmp_path / "proj")
    os.makedirs(root)
    return layout.Layout(root), os.path.join(root, "out")


def test_a_manifest_gets_a_new_identity_on_every_write(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(out)
    seen = [
        manifests.begin(lay, out, "r", "z:t").identity,
        manifests.finish(lay, out, "r", "z:t").identity,
        manifests.begin(lay, out, "r", "z:t").identity,
        manifests.finish(lay, out, "r", "z:t").identity,
    ]
    assert len(set(seen)) == 4
    read = manifests.read(lay, out)
    assert read is not None and read.identity == seen[-1]


def test_being_written_accounts_for_nothing(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(out)
    Path(os.path.join(out, "f")).write_text("x")
    now = manifests.scan(out)["f"]
    done = manifests.finish(lay, out, "r", "z:t")
    assert manifests.accounts_for(done, "f", os.path.join(out, "f"), now)
    begun = manifests.begin(lay, out, "r", "z:t")
    assert begun.state == manifests.ManifestState.BEING_WRITTEN and not manifests.accounts_for(
        begun, "f", os.path.join(out, "f"), now
    )
    assert not manifests.accounts_for(None, "f", os.path.join(out, "f"), now)


def test_a_changed_file_is_not_accounted_for(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(out)
    path = os.path.join(out, "f")
    Path(path).write_text("x")
    done = manifests.finish(lay, out, "r", "z:t")
    Path(path).write_text("longer")
    assert not manifests.accounts_for(done, "f", os.path.join(out, "f"), manifests.scan(out)["f"])


def test_scan_records_links_dirs_and_missing_locations(tmp_path):
    _, out = _setup(tmp_path)
    assert manifests.scan(out) == {}
    os.makedirs(os.path.join(out, "d"))
    os.symlink("d", os.path.join(out, "l"))
    found = manifests.scan(out)
    assert (
        found["d"].kind == entries.FileKind.DIR
        and found["l"].kind == entries.FileKind.LINK
        and found["l"].target == "d"
    )


def test_empty_deletes_what_the_manifest_accounts_for_and_rescues_the_rest(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(os.path.join(out, "sub"))
    Path(os.path.join(out, "sub", "mine.txt")).write_text("a")
    done = manifests.finish(lay, out, "r", "z:t")
    Path(os.path.join(out, "sub", "theirs.txt")).write_text("b")
    Path(os.path.join(out, "top.txt")).write_text("c")
    moved = restore.empty(lay, out, done)
    assert sorted(os.path.relpath(m.original, out) for m in moved) == ["sub/theirs.txt", "top.txt"]
    assert os.listdir(out) == []
    for m in moved:
        assert m.moved_to.startswith(lay.sub("rescued"))
        assert os.path.exists(m.moved_to)
        assert not os.path.exists(m.original)
    by_name = {os.path.relpath(m.original, out): m for m in moved}
    assert Path(by_name["sub/theirs.txt"].moved_to).read_text() == "b"
    assert by_name["sub/theirs.txt"].moved_to.endswith("sub/theirs.txt")
    assert Path(by_name["top.txt"].moved_to).read_text() == "c"


def test_empty_with_no_manifest_rescues_everything(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(out)
    Path(os.path.join(out, "f")).write_text("x")
    assert len(restore.empty(lay, out, None)) == 1
    assert os.listdir(out) == []


def test_empty_creates_a_missing_directory_and_replaces_a_file(tmp_path):
    lay, out = _setup(tmp_path)
    assert restore.empty(lay, out, None) == [] and os.path.isdir(out)
    os.rmdir(out)
    Path(out).write_text("a file")
    moved = restore.empty(lay, out, None)
    assert len(moved) == 1 and os.path.isdir(out)


@pytest.mark.skipif(sys.platform == "win32", reason="needs symbolic links")
def test_empty_moves_a_link_to_a_directory_and_leaves_the_target_alone(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(out)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    os.symlink(str(target), os.path.join(out, "link"))
    moved = restore.empty(lay, out, None)
    assert [os.path.relpath(m.original, out) for m in moved] == ["link"]
    assert os.path.islink(moved[0].moved_to)
    assert os.listdir(out) == []
    assert (target / "keep.txt").read_text() == "keep"


def test_finish_with_a_scan_from_before_lists_only_what_is_new_or_changed(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(out)
    Path(os.path.join(out, "old.txt")).write_text("old")
    before = manifests.scan(out)
    Path(os.path.join(out, "new.txt")).write_text("new")
    done = manifests.finish(lay, out, "r", "z:t", before=before)
    assert list(done.files) == ["new.txt"]


def test_finish_with_a_scan_from_before_keeps_what_the_old_manifest_accounts_for(tmp_path):
    lay, out = _setup(tmp_path)
    os.makedirs(out)
    Path(os.path.join(out, "ours.txt")).write_text("ours")
    Path(os.path.join(out, "theirs.txt")).write_text("theirs")
    scanned = manifests.scan(out)
    old = manifests.Manifest(
        "i", manifests.ManifestState.WRITTEN, "r0", "z:t", None, (), {"ours.txt": scanned["ours.txt"]}
    )
    before = manifests.scan(out)
    done = manifests.finish(lay, out, "r", "z:t", before=before, old=old)
    assert list(done.files) == ["ours.txt"]
