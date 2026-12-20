"""A trie of absolute paths, for finding writes that collide and reads that touch a write (wiki Architecture §4)."""

import os


def _parts(path: str) -> list[str]:
    """Split a path into its components.

    Args:
        path: An absolute path.

    Returns:
        The non-empty components of the normalised path.
    """
    return [p for p in os.path.normpath(path).split(os.sep) if p]


class _Node[T]:
    """One directory of the trie: its sub-directories and the entries that end here."""

    __slots__ = ("children", "entries")

    def __init__(self) -> None:
        """Make a node with no children and no entries."""
        self.children: dict[str, _Node[T]] = {}
        self.entries: list[tuple[str, T]] = []


class PathTrie[T]:
    """Absolute paths, each with an owner. Paths are normalised, so `a//b/` and `a/b` are the same path."""

    def __init__(self) -> None:
        """Make an empty trie."""
        self._root: _Node[T] = _Node()

    def overlaps(self, path: str) -> list[tuple[str, T]]:
        """Find the `(path, owner)` pairs already in the trie whose path is `path`, contains it or is inside it.

        Containing paths come first, nearest the root first, then the same path, then those inside it.

        Args:
            path: An absolute path.

        Returns:
            The overlapping entries, in that order.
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
        """Put a path in the trie, and report what it overlaps.

        Args:
            path: An absolute path.
            owner: Whoever writes or reads the path. Compared by identity in `remove`.

        Returns:
            What `overlaps` finds for `path` before it goes in.
        """
        found = self.overlaps(path)
        node = self._root
        for part in _parts(path):
            node = node.children.setdefault(part, _Node[T]())
        node.entries.append((os.path.normpath(path), owner))
        return found

    def remove(self, path: str, owner: T) -> None:
        """Take an owner's entry for a path out of the trie. Does nothing when there is none.

        Args:
            path: The path the entry was added with.
            owner: The owner the entry was added with, matched by identity.
        """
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
