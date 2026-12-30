"""Public contract tests for c20_config_bus."""

from __future__ import annotations

import unittest

from c20_config_bus.bus import ConfigBus
from c20_config_bus.parser import ConfigSource
from c20_config_bus.validator import ConfigValidationError, ConfigValidator, FieldRule


class TestPublicConfigBus(unittest.TestCase):
    def test_multi_source_reload_bumps_version_by_one(self) -> None:
        validator = ConfigValidator([FieldRule("server.port", required=True, expected_type=int, min_value=1)])
        bus = ConfigBus(validator=validator)
        seen: list[int] = []
        bus.subscribe(lambda snap: seen.append(snap.version))

        res = bus.reload(
            [
                ConfigSource("defaults", "dict", {"server": {"host": "localhost", "port": 8000}}),
                ConfigSource("override", "kv", "server.port=8080\n"),
            ]
        )

        self.assertTrue(res.changed)
        self.assertEqual(res.snapshot.version, 1)
        self.assertEqual(bus.version, 1)
        self.assertEqual(res.snapshot.get("server.port"), 8080)
        self.assertEqual(res.snapshot.get("server.host"), "localhost")
        self.assertEqual(seen, [1])

    def test_validation_failure_does_not_publish_partial_config(self) -> None:
        validator = ConfigValidator(
            [FieldRule("server.port", required=True, expected_type=int, min_value=1024, max_value=65535)]
        )
        bus = ConfigBus(validator=validator)
        bus.reload([ConfigSource("base", "dict", {"server": {"host": "127.0.0.1", "port": 8080}})])

        received: list[int] = []
        bus.subscribe(lambda snap: received.append(snap.version))

        with self.assertRaises(ConfigValidationError):
            bus.reload(
                [
                    ConfigSource("s1", "dict", {"server": {"host": "0.0.0.0", "port": 8080}}),
                    ConfigSource("s2", "kv", "server.port=80\n"),
                ]
            )

        self.assertEqual(bus.version, 1)
        self.assertEqual(bus.current_snapshot().get("server.host"), "127.0.0.1")
        self.assertEqual(bus.current_snapshot().get("server.port"), 8080)
        self.assertEqual(received, [])

    def test_rollback_restores_previous_config(self) -> None:
        bus = ConfigBus()
        bus.reload([ConfigSource("v1", "dict", {"mode": "safe"})])
        bus.reload([ConfigSource("v2", "dict", {"mode": "fast"})])
        res = bus.rollback()
        self.assertTrue(res.changed)
        self.assertEqual(bus.current_snapshot().get("mode"), "safe")


if __name__ == "__main__":
    unittest.main()
