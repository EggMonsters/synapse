"""Directory tree operations with cached path indexing."""

from __future__ import annotations

from .node import DirNode, validate_dir_name
from .path_cache import PathCache


class DirectoryTree:
    """In-memory directory tree supporting reparenting and cached lookups."""

    def __init__(self) -> None:
        self._root_id = "root"
        self._counter = 0
        self._nodes: dict[str, DirNode] = {
            self._root_id: DirNode(node_id=self._root_id, name="", parent_id=None)
        }
        self._cache = PathCache()
        self._cache.set_path(self._root_id, "/")

    @property
    def root_id(self) -> str:
        return self._root_id

    def _join_path(self, parent_path: str, name: str) -> str:
        if parent_path == "/":
            return f"/{name}"
        return f"{parent_path}/{name}"

    def add_dir(self, parent_id: str, name: str, node_id: str | None = None) -> str:
        """Create a new directory under parent_id."""
        if parent_id not in self._nodes:
            raise ValueError(f"unknown parent_id: {parent_id}")
        valid_name = validate_dir_name(name)
        parent = self._nodes[parent_id]
        for child_id in parent.children:
            if self._nodes[child_id].name == valid_name:
                raise ValueError(f"duplicate directory name '{valid_name}' under '{parent_id}'")

        if node_id is None:
            self._counter += 1
            assigned_id = f"node-{self._counter}"
            while assigned_id in self._nodes:
                self._counter += 1
                assigned_id = f"node-{self._counter}"
        else:
            if not node_id or node_id in self._nodes:
                raise ValueError(f"invalid or duplicate node_id: {node_id}")
            assigned_id = node_id

        node = DirNode(node_id=assigned_id, name=valid_name, parent_id=parent_id)
        self._nodes[assigned_id] = node
        parent.children.append(assigned_id)

        parent_path = self._cache.get_path(parent_id) or "/"
        self._cache.set_path(assigned_id, self._join_path(parent_path, valid_name))
        return assigned_id

    def move_dir(self, node_id: str, new_parent_id: str) -> None:
        """Move an existing directory under a new parent directory."""
        if node_id == self._root_id:
            raise ValueError("cannot move root directory")
        if node_id not in self._nodes:
            raise ValueError(f"unknown node_id: {node_id}")
        if new_parent_id not in self._nodes:
            raise ValueError(f"unknown new_parent_id: {new_parent_id}")
        if node_id == new_parent_id:
            raise ValueError("cannot move a directory into itself")

        node = self._nodes[node_id]
        if node.parent_id == new_parent_id:
            return

        old_parent = self._nodes[node.parent_id] if node.parent_id is not None else None
        if old_parent is not None:
            old_parent.children.remove(node_id)

        new_parent = self._nodes[new_parent_id]
        for child_id in new_parent.children:
            if self._nodes[child_id].name == node.name:
                raise ValueError(f"duplicate directory name '{node.name}' under '{new_parent_id}'")

        node.parent_id = new_parent_id
        new_parent.children.append(node_id)

        parent_path = self._cache.get_path(new_parent_id) or "/"
        self._cache.set_path(node_id, self._join_path(parent_path, node.name))

    def get_path(self, node_id: str) -> str:
        """Return the canonical path for node_id."""
        if node_id not in self._nodes:
            raise KeyError(node_id)
        cached = self._cache.get_path(node_id)
        if cached is None:
            raise KeyError(node_id)
        return cached

    def resolve_path(self, path: str) -> str | None:
        """Resolve a canonical path to its node_id, or None if not found."""
        return self._cache.get_node_id(path)

    def search(self, query: str) -> list[str]:
        """Return sorted paths matching the substring query."""
        return self._cache.search(query)

    def list_children(self, parent_id: str) -> list[str]:
        """Return direct child node IDs under parent_id."""
        if parent_id not in self._nodes:
            raise KeyError(parent_id)
        return list(self._nodes[parent_id].children)

    def list_subtree_paths(self, node_id: str) -> list[str]:
        """Return sorted canonical paths for node_id and all of its descendants."""
        if node_id not in self._nodes:
            raise KeyError(node_id)
        result: list[str] = []
        stack = [node_id]
        while stack:
            current = stack.pop()
            result.append(self.get_path(current))
            stack.extend(self._nodes[current].children)
        return sorted(result)
