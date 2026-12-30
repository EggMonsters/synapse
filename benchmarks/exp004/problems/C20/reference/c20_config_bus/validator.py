"""Schema and custom rule validation for merged configurations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


class ConfigValidationError(ValueError):
    """Raised when merged configuration violates schema or custom rules."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class FieldRule:
    """Validation rule targeting a dotted path in the configuration."""

    path: str
    required: bool = False
    expected_type: type | tuple[type, ...] | None = None
    min_value: int | float | None = None
    max_value: int | float | None = None
    allowed_values: tuple[Any, ...] | None = None


_MISSING = object()


def _lookup_path(config: dict[str, Any], dotted_path: str) -> Any:
    cursor: Any = config
    for segment in dotted_path.split("."):
        if isinstance(cursor, dict) and segment in cursor:
            cursor = cursor[segment]
        else:
            return _MISSING
    return cursor


def _matches_type(value: Any, expected: type | tuple[type, ...]) -> bool:
    types = expected if isinstance(expected, tuple) else (expected,)
    if isinstance(value, bool):
        return bool in types
    return isinstance(value, types)


class ConfigValidator:
    """Validates a configuration dictionary against FieldRules and custom checks."""

    def __init__(
        self,
        rules: list[FieldRule] | None = None,
        custom_checks: list[Callable[[dict[str, Any]], str | None]] | None = None,
    ) -> None:
        self._rules = list(rules or [])
        self._custom_checks = list(custom_checks or [])

    def validate(self, config: dict[str, Any]) -> None:
        """Validate config, raising ConfigValidationError on any violation."""
        errors: list[str] = []
        for rule in self._rules:
            value = _lookup_path(config, rule.path)
            if value is _MISSING:
                if rule.required:
                    errors.append(f"missing required field '{rule.path}'")
                continue
            if rule.expected_type is not None and not _matches_type(value, rule.expected_type):
                errors.append(f"field '{rule.path}' has invalid type {type(value).__name__}")
                continue
            if rule.min_value is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
                if value < rule.min_value:
                    errors.append(f"field '{rule.path}' value {value} < min {rule.min_value}")
            if rule.max_value is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
                if value > rule.max_value:
                    errors.append(f"field '{rule.path}' value {value} > max {rule.max_value}")
            if rule.allowed_values is not None and value not in rule.allowed_values:
                errors.append(f"field '{rule.path}' value {value!r} not in allowed set")

        for check in self._custom_checks:
            message = check(config)
            if message:
                errors.append(message)

        if errors:
            raise ConfigValidationError(errors)
