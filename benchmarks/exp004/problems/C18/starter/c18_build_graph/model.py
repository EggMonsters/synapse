"""Data models and exception types for the build graph engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class CycleError(ValueError):
    """Raised when a cyclic dependency is detected in the build graph."""


class BuildExecutionError(RuntimeError):
    """Raised when a target action fails during build execution."""


@dataclass(frozen=True)
class TargetSpec:
    """Specification for a build target node."""

    name: str
    deps: tuple[str, ...]
    action: Callable[[dict[str, Any]], Any]
    input_fingerprint: str = ""


@dataclass(frozen=True)
class BuildSnapshot:
    """Published state of a completed build."""

    version: int = 0
    input_fingerprints: dict[str, str] = field(default_factory=dict)
    dep_signatures: dict[str, tuple[str, ...]] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BuildResult:
    """Summary returned after a build invocation."""

    executed: list[str]
    skipped: list[str]
    snapshot_version: int
