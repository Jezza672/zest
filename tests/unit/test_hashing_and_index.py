"""File and tree hashing, and the file index (wiki Architecture §5, §6, J33)."""

import hashlib
import os
import time

from zest.state import hashing
from zest.state.fileindex import GRANULARITY_NS, FileIndex, Record, trusted
from zest.state.layout import Layout, create_root


def sha(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def names(files) -> list[str]:
    return [f.rel for f in files]


# files and trees -----------------------------------------------------------------------------------------


def test_a_file_digest_is_the_sha256_of_its_content(tmp_path):
    (tmp_path / "f").write_bytes(b"hello")
    assert hashing.digest_file(str(tmp_path / "f")) == sha(b"hello")


def test_a_file_bigger_than_one_chunk_is_hashed_whole(tmp_path):
    data = os.urandom(hashing.CHUNK * 2 + 17)
    (tmp_path / "big").write_bytes(data)
    assert hashing.digest_file(str(tmp_path / "big")) == sha(data)


def test_a_tree_lists_every_file_sorted_by_relative_name(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "z.txt").write_text("z")
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b" / "c").mkdir()
    (tmp_path / "b" / "c" / "d.txt").write_text("d")
    assert names(hashing.walk_tree(str(tmp_path))) == ["a.txt", "b/c/d.txt", "b/z.txt"]


def test_a_tree_includes_names_that_start_with_a_dot(tmp_path):
    (tmp_path / ".hidden").write_text("x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    assert names(hashing.walk_tree(str(tmp_path))) == [".git/HEAD", ".hidden"]


def test_a_tree_follows_a_link_to_a_directory(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.txt").write_text("f")
    (tmp_path / "root").mkdir()
    os.symlink(tmp_path / "real", tmp_path / "root" / "linked")
    assert names(hashing.walk_tree(str(tmp_path / "root"))) == ["linked/f.txt"]


def test_a_tree_goes_round_a_loop_once(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f.txt").write_text("f")
    os.symlink(tmp_path / "d", tmp_path / "d" / "again")
    assert names(hashing.walk_tree(str(tmp_path / "d"))) == ["f.txt"]


def test_two_links_to_one_directory_list_it_under_both_names(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.txt").write_text("f")
    (tmp_path / "root").mkdir()
    os.symlink(tmp_path / "real", tmp_path / "root" / "one")
    os.symlink(tmp_path / "real", tmp_path / "root" / "two")
    assert names(hashing.walk_tree(str(tmp_path / "root"))) == ["one/f.txt", "two/f.txt"]


def test_a_link_that_leads_nowhere_is_left_out(tmp_path):
    (tmp_path / "f.txt").write_text("f")
    os.symlink(tmp_path / "missing", tmp_path / "broken")
    assert names(hashing.walk_tree(str(tmp_path))) == ["f.txt"]


def test_skipped_paths_are_left_out_with_everything_below(tmp_path):
    (tmp_path / ".zest").mkdir()
    (tmp_path / ".zest" / "x").write_text("x")
    (tmp_path / "zest-out").mkdir()
    (tmp_path / "zest-out" / "mine.txt").write_text("m")
    (tmp_path / "keep.txt").write_text("k")
    skip = {str(tmp_path / ".zest"), str(tmp_path / "zest-out")}
    assert names(hashing.walk_tree(str(tmp_path), skip)) == ["keep.txt"]


def test_a_skipped_directory_is_left_out_when_the_root_is_reached_through_a_link(tmp_path):
    (tmp_path / "real" / "mine").mkdir(parents=True)
    (tmp_path / "real" / "mine" / "out.txt").write_text("o")
    (tmp_path / "real" / "keep.txt").write_text("k")
    os.symlink(tmp_path / "real", tmp_path / "linked")
    skip = {str(tmp_path / "real" / "mine")}
    assert names(hashing.walk_tree(str(tmp_path / "linked"), skip)) == ["keep.txt"]


def test_the_digest_of_a_tree_changes_when_a_file_is_added_removed_or_edited(tmp_path):
    (tmp_path / "a").write_text("a")

    def digest() -> bytes:
        files = hashing.walk_tree(str(tmp_path))
        return hashing.tree_digest(files, lambda f: hashing.digest_file(f.path))

    one = digest()
    (tmp_path / "b").write_text("b")
    two = digest()
    assert two != one
    (tmp_path / "b").unlink()
    assert digest() == one
    (tmp_path / "a").write_text("A")
    assert digest() != one


def test_the_digest_of_a_tree_depends_on_names_as_well_as_content(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "y").mkdir()
    (tmp_path / "x" / "f").write_text("same")
    (tmp_path / "y" / "g").write_text("same")

    def digest(directory: str) -> bytes:
        return hashing.tree_digest(hashing.walk_tree(directory), lambda f: hashing.digest_file(f.path))

    assert digest(str(tmp_path / "x")) != digest(str(tmp_path / "y"))


# the file index ------------------------------------------------------------------------------------------


def later() -> int:
    """A stamp well after any file the tests make, so that records of them aren't racy."""
    return time.time_ns() + 60 * GRANULARITY_NS


def make_index(tmp_path, clock=later) -> FileIndex:
    layout = create_root(str(tmp_path))
    (tmp_path / ".zest" / "state").mkdir(exist_ok=True)
    return FileIndex(layout, clock)


def old_file(tmp_path, name: str, data: bytes) -> str:
    """A file with an old modification time."""
    path = tmp_path / name
    path.write_bytes(data)
    then = time.time() - 3600
    os.utime(path, (then, then))
    return str(path)


def test_a_file_whose_stat_matches_isnt_read_again(tmp_path):
    path = old_file(tmp_path, "f", b"data")
    index = make_index(tmp_path)
    first = index.digest(path)
    assert first == sha(b"data")
    assert index.hashed == 1
    assert index.digest(path) == first
    assert index.hashed == 1


def test_a_file_that_changed_is_hashed_again(tmp_path):
    path = old_file(tmp_path, "f", b"data")
    index = make_index(tmp_path)
    index.digest(path)
    with open(path, "ab") as f:
        f.write(b"more")
    assert index.digest(path) == sha(b"datamore")
    assert index.hashed == 2


def test_a_same_size_rewrite_within_the_granularity_is_hashed_again(tmp_path):
    """A record made at a time within the timestamp granularity of the file's own timestamps can't be trusted:
    a rewrite in the same tick leaves the stat as it was."""
    stat = (4, 1_000_000_000, 1_000_000_000, 7, 1)
    racy = Record(stat, 1_000_000_000 + GRANULARITY_NS // 2, sha(b"data"))
    settled = Record(stat, 1_000_000_000 + GRANULARITY_NS * 2, sha(b"data"))
    assert not trusted(racy, stat)
    assert trusted(settled, stat)


def test_a_fingerprint_record_is_held_to_the_racy_clean_rule_too(tmp_path):
    stat = (4, 1_000_000_000, 1_000_000_000, 7, 1)
    assert not trusted(Record(stat, 1_000_000_000, sha(b"raw"), sha(b"fp")), stat)
    assert trusted(Record(stat, 1_000_000_000 + GRANULARITY_NS * 2, sha(b"raw"), sha(b"fp")), stat)


def test_a_fingerprint_record_that_fails_only_on_time_keeps_its_fingerprint_when_the_content_is_the_same(tmp_path):
    path = str(tmp_path / "f")
    (tmp_path / "f").write_bytes(b"stamp 1\nbody\n")
    index = make_index(tmp_path)
    key = hashing.stat_key(os.stat(path))
    index.record(path, key, sha(b"stamp 1\nbody\n"), sha(b"body\n"), stamp=key[1])  # racy
    assert index.digest(path) == sha(b"body\n")
    assert index.hashed == 1  # read again to check
    assert index.digest(path) == sha(b"body\n")
    assert index.hashed == 1  # and trusted afterwards, because the new record is settled


def test_a_fingerprint_record_that_fails_on_time_and_whose_content_differs_loses_its_fingerprint(tmp_path):
    path = str(tmp_path / "f")
    (tmp_path / "f").write_bytes(b"new content")
    index = make_index(tmp_path)
    key = hashing.stat_key(os.stat(path))
    index.record(path, key, sha(b"old content"), sha(b"old fingerprint"), stamp=key[1])
    assert index.digest(path) == sha(b"new content")


def test_a_file_written_just_now_is_hashed_again_with_the_filesystem_clock(tmp_path):
    """With no clock injected the stamp is a timestamp from the filesystem that holds `.zest/`, so a file
    written within the granularity of it isn't trusted by its stat."""
    layout = create_root(str(tmp_path))
    index = FileIndex(layout)
    path = tmp_path / "fresh"
    path.write_bytes(b"data")
    assert index.digest(str(path)) == sha(b"data")
    assert index.digest(str(path)) == sha(b"data")
    assert index.hashed == 2
    assert os.path.exists(layout.sub("state", "stamp"))


def test_a_changed_inode_or_device_is_a_miss(tmp_path):
    path = old_file(tmp_path, "f", b"data")
    index = make_index(tmp_path)
    info = os.stat(path)
    key = hashing.stat_key(info)
    index.digest(path)
    assert index.lookup(path, key) is not None
    size, mtime, ctime, ino, dev = key
    assert index.lookup(path, (size, mtime, ctime, ino + 1, dev)) is None
    assert index.lookup(path, (size, mtime, ctime, ino, dev + 1)) is None


def test_the_fingerprint_digest_is_used_in_place_of_the_raw_one(tmp_path):
    path = old_file(tmp_path, "f", b"stamp 1\nbody\n")
    index = make_index(tmp_path)
    key = hashing.stat_key(os.stat(path))
    index.record(path, key, sha(b"stamp 1\nbody\n"), sha(b"body\n"))
    assert index.digest(path) == sha(b"body\n")
    assert index.raw_digest(path) == sha(b"stamp 1\nbody\n")


def test_a_fingerprint_is_lost_when_the_file_changes(tmp_path):
    path = old_file(tmp_path, "f", b"stamp 1\nbody\n")
    index = make_index(tmp_path)
    index.record(path, hashing.stat_key(os.stat(path)), sha(b"stamp 1\nbody\n"), sha(b"body\n"))
    with open(path, "ab") as f:
        f.write(b"x")
    assert index.digest(path) == sha(b"stamp 1\nbody\nx")


def test_two_writers_merge_what_each_learned(tmp_path):
    one_path = old_file(tmp_path, "one", b"1")
    two_path = old_file(tmp_path, "two", b"2")
    first = make_index(tmp_path)
    second = FileIndex(first.layout, later)
    first.digest(one_path)
    second.digest(two_path)
    first.save()
    second.save()
    merged = FileIndex(first.layout, later)
    assert merged.digest(one_path) == sha(b"1")
    assert merged.digest(two_path) == sha(b"2")
    assert merged.hashed == 0


def test_records_made_by_another_process_are_taken_in_by_merge(tmp_path):
    path = old_file(tmp_path, "f", b"data")
    worker = make_index(tmp_path)
    worker.digest(path)
    invoker = FileIndex(worker.layout, later)
    invoker.merge(worker.export([path]))
    assert invoker.digest(path) == sha(b"data")
    assert invoker.hashed == 0


def test_a_clock_decides_the_stamp_of_a_record(tmp_path):
    path = old_file(tmp_path, "f", b"data")
    index = make_index(tmp_path, clock=lambda: 42)
    index.digest(path)
    assert index.lookup(path, hashing.stat_key(os.stat(path))) is None  # stamp 42 is before the file's times


def test_a_missing_or_damaged_index_file_is_an_empty_index(tmp_path):
    layout = Layout(str(tmp_path))
    index = FileIndex(layout)
    assert index.lookup(str(tmp_path / "x"), (0, 0, 0, 0, 0)) is None
    (tmp_path / ".zest" / "state").mkdir(parents=True)
    (tmp_path / ".zest" / "state" / "files").write_bytes(b"not a pickle")
    assert FileIndex(layout).lookup(str(tmp_path / "x"), (0, 0, 0, 0, 0)) is None
