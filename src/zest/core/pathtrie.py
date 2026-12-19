"""A trie of absolute paths, for finding writes that collide and reads that touch a write (wiki Architecture §4)."""

import os


def _parts(path: str) -> list[str]:
    return [p for p in os.path.normpath(path).split(os.sep) if p]


class _Node[T]:
    __slots__ = ("children", "entries")

    def __init__(self) -> None:
        self.children: dict[str, _Node[T]] = {}
        self.entries: list[tuple[str, T]] = []


class PathTrie[T]:
    """Absolute paths, each with an owner. Paths are normalised, so `a//b/` and `a/b` are the same path."""

    def __init__(self) -> None:
        self._root: _Node[T] = _Node()

    def overlaps(self, path: str) -> list[tuple[str, T]]:
        """The `(path, owner)` pairs already in the trie whose path is `path`, contains it or is inside it.

        Containing paths come first, nearest the root first, then the same path, then those inside it.
        """
        found: list[tuple[str, T]] = []
        node = self._root
        for part in _parts(path):
            found.extend(node.entries)
            nxt = node.children.get(part)
            if nxt is None:
                return found
            node = nxt
        todo = [node]
        while todo:
            current = todo.pop()
            found.extend(current.entries)
            todo.extend(current.children.values())
        return found

    def add(self, path: str, owner: T) -> list[tuple[str, T]]:
        """Put `path` in the trie for `owner`, and return what `overlaps` found for it before it went in."""
        found = self.overlaps(path)
        node = self._root
        for part in _parts(path):
            node = node.children.setdefault(part, _Node[T]())
        node.entries.append((os.path.normpath(path), owner))
        return found

    def remove(self, path: str, owner: T) -> None:
        """Take `owner`'s entry for `path` out of the trie. Does nothing when there is none."""
        node = self._root
        for part in _parts(path):
            nxt = node.children.get(part)
            if nxt is None:
                return
            node = nxt
        for i, (_, held) in enumerate(node.entries):
            if held is owner:
                del node.entries[i]
                return
