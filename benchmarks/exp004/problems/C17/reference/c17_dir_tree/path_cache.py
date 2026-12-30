"""Bidirectional node-to-path cache and substring search."""

from __future__ import annotations


def normalize_path(path: str) -> str:
    """Normalize a canonical directory path."""
    if not path:
        return "/"
    if path != "/" and path.endswith("/"):
        return path.rstrip("/")
    return path


class PathCache:
    """Caches canonical paths for directory nodes with strict 1-to-1 consistency."""

    def __init__(self) -> None:
        self._id_to_path: dict[str, str] = {}
        self._path_to_id: dict[str, str] = {}

    def set_path(self, node_id: str, path: str) -> None:
        """Associate node_id with its canonical path, removing any stale path entry."""
        normalized = normalize_path(path)
        old_path = self._id_to_path.get(node_id)
        if old_path is not None and old_path != normalized:
            if self._path_to_id.get(old_path) == node_id:
                del self._path_to_id[old_path]
        self._id_to_path[node_id] = normalized
        self._path_to_id[normalized] = node_id

    def remove_node(self, node_id: str) -> None:
        """Remove a node from the path cache."""
        old_path = self._id_to_path.pop(node_id, None)
        if old_path is not None and self._path_to_id.get(old_path) == node_id:
            del self._path_to_id[old_path]

    def get_path(self, node_id: str) -> str | None:
        """Return cached path for node_id, if present."""
        return self._id_to_path.get(node_id)

    def get_node_id(self, path: str) -> str | None:
        """Resolve a canonical path to its node_id."""
        return self._path_to_id.get(normalize_path(path))

    def search(self, query: str) -> list[str]:
        """Return sorted cached paths containing query."""
        return sorted(path for path in self._path_to_id if query in path)

    def all_paths(self) -> list[str]:
        """Return all cached paths in sorted order."""
        return sorted(self._path_to_id.keys())
