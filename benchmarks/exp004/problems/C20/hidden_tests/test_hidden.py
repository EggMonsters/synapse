"""Hidden verification tests for c20_config_bus."""

from __future__ import annotations

import unittest

from c20_config_bus.bus import ConfigBus
from c20_config_bus.parser import ConfigParseError, ConfigSource
from c20_config_bus.validator import ConfigValidationError, ConfigValidator, FieldRule


class TestHiddenConfigBus(unittest.TestCase):
    def test_validation_and_parse_failures_leave_version_unchanged_and_send_no_notifications(self) -> None:
        validator = ConfigValidator(
            [
                FieldRule("db.port", required=True, expected_type=int, min_value=1024, max_value=65535),
                FieldRule("env", required=True, expected_type=str, allowed_values=("dev", "prod")),
            ]
        )
        bus = ConfigBus(validator=validator)
        bus.reload(
            [
                ConfigSource("defaults", "dict", {"env": "dev", "db": {"host": "db1", "port": 5432}}),
            ]
        )
        events: list[int] = []
        bus.subscribe(lambda s: events.append(s.version))

        # Failure 1: later source violates validation
        with self.assertRaises(ConfigValidationError):
            bus.reload(
                [
                    ConfigSource("s1", "dict", {"env": "prod", "db": {"host": "db2", "port": 5432}}),
                    ConfigSource("s2", "kv", "db.port=22\n"),
                ]
            )
        self.assertEqual(bus.version, 1)
        self.assertEqual(bus.current_snapshot().to_dict(), {"env": "dev", "db": {"host": "db1", "port": 5432}})
        self.assertEqual(events, [])

        # Failure 2: later source fails parsing
        with self.assertRaises(ConfigParseError):
            bus.reload(
                [
                    ConfigSource("s1", "dict", {"env": "prod", "db": {"host": "db3", "port": 5432}}),
                    ConfigSource("s2", "json", "{not-valid-json"),
                ]
            )
        self.assertEqual(bus.version, 1)
        self.assertEqual(bus.current_snapshot().get("db.host"), "db1")
        self.assertEqual(events, [])

    def test_successful_multi_source_reload_increments_version_by_exactly_one(self) -> None:
        bus = ConfigBus()
        seen_versions: list[int] = []
        bus.subscribe(lambda s: seen_versions.append(s.version))

        res = bus.reload(
            [
                ConfigSource("s1", "dict", {"a": 1, "nested": {"x": 10}}),
                ConfigSource("s2", "json", '{"b": 2, "nested": {"y": 20}}'),
                ConfigSource("s3", "kv", "nested.z=30\nflag=true\n"),
            ]
        )
        self.assertTrue(res.changed)
        self.assertEqual(res.snapshot.version, 1)
        self.assertEqual(bus.version, 1)
        self.assertEqual(seen_versions, [1])
        self.assertEqual(
            res.snapshot.to_dict(),
            {"a": 1, "b": 2, "flag": True, "nested": {"x": 10, "y": 20, "z": 30}},
        )

    def test_subscriber_exception_does_not_block_other_subscribers(self) -> None:
        bus = ConfigBus()
        called: list[str] = []

        bus.subscribe(lambda s: called.append(f"s1:{s.version}"), subscriber_id="s1")

        def failing_cb(_snap: object) -> None:
            called.append("s2:boom")
            raise RuntimeError("subscriber crashed")

        bus.subscribe(failing_cb, subscriber_id="s2")
        bus.subscribe(lambda s: called.append(f"s3:{s.version}"), subscriber_id="s3")

        res = bus.reload([ConfigSource("cfg", "dict", {"k": "v"})])

        self.assertTrue(res.changed)
        self.assertEqual(bus.version, 1)
        self.assertEqual(called, ["s1:1", "s2:boom", "s3:1"])
        self.assertEqual(res.dispatch.notified, ["s1", "s3"])
        self.assertEqual(len(res.dispatch.errors), 1)
        self.assertEqual(res.dispatch.errors[0].subscriber_id, "s2")
        self.assertIsInstance(res.dispatch.errors[0].error, RuntimeError)

    def test_old_snapshots_are_deeply_immutable(self) -> None:
        bus = ConfigBus()
        raw_input = {"service": {"name": "api", "ports": [8080, 8081]}}
        res1 = bus.reload([ConfigSource("v1", "dict", raw_input)])
        snap1 = res1.snapshot

        # Mutating caller input must not affect snap1
        raw_input["service"]["name"] = "mutated"
        raw_input["service"]["ports"].append(9999)
        self.assertEqual(snap1.get("service.name"), "api")
        self.assertEqual(list(snap1.get("service.ports")), [8080, 8081])

        # Direct mutation attempts on snapshot mappings must raise TypeError
        with self.assertRaises(TypeError):
            snap1.data["service"] = {}  # type: ignore[index]
        with self.assertRaises(TypeError):
            snap1.data["service"]["name"] = "hacked"  # type: ignore[index]
        self.assertIsInstance(snap1.data["service"]["ports"], tuple)

        # Subsequent reload must not alter snap1
        bus.reload([ConfigSource("v2", "dict", {"service": {"name": "worker", "ports": [9000]}})])
        self.assertEqual(snap1.version, 1)
        self.assertEqual(snap1.to_dict(), {"service": {"name": "api", "ports": [8080, 8081]}})

    def test_duplicate_effective_config_does_not_bump_version_or_notify(self) -> None:
        bus = ConfigBus()
        events: list[int] = []
        bus.subscribe(lambda s: events.append(s.version))

        r1 = bus.reload(
            [
                ConfigSource("a", "dict", {"db": {"host": "h1", "port": 5432}}),
            ]
        )
        self.assertTrue(r1.changed)
        self.assertEqual(bus.version, 1)
        self.assertEqual(events, [1])

        # Same effective config built from different source formats
        r2 = bus.reload(
            [
                ConfigSource("a", "json", '{"db": {"host": "h1"}}'),
                ConfigSource("b", "kv", "db.port=5432\n"),
            ]
        )
        self.assertFalse(r2.changed)
        self.assertEqual(r2.snapshot.version, 1)
        self.assertEqual(bus.version, 1)
        self.assertEqual(events, [1])
        self.assertEqual(r2.dispatch.notified, [])

    def test_rollback_by_version_and_invalid_rollback_atomicity(self) -> None:
        bus = ConfigBus()
        with self.assertRaises(ValueError):
            bus.rollback()

        bus.reload([ConfigSource("s1", "dict", {"label": "甲", "n": 1})])
        bus.reload([ConfigSource("s2", "dict", {"label": "乙", "n": 2})])
        bus.reload([ConfigSource("s3", "dict", {"label": "丙", "n": 3})])

        events: list[tuple[int, str]] = []
        bus.subscribe(lambda s: events.append((s.version, str(s.get("label")))))

        # Invalid target version leaves state unchanged and sends no notification
        with self.assertRaises(ValueError):
            bus.rollback(target_version=99)
        self.assertEqual(bus.version, 3)
        self.assertEqual(events, [])

        # Rollback to version 1
        res = bus.rollback(target_version=1)
        self.assertTrue(res.changed)
        self.assertEqual(res.snapshot.version, 4)
        self.assertEqual(res.snapshot.get("label"), "甲")
        self.assertEqual(events, [(4, "甲")])

        # Rolling back again to version 1 (identical data) is a no-op
        res_dup = bus.rollback(target_version=1)
        self.assertFalse(res_dup.changed)
        self.assertEqual(bus.version, 4)
        self.assertEqual(events, [(4, "甲")])

    def test_bool_does_not_pass_integer_field_rule(self) -> None:
        validator = ConfigValidator([FieldRule("workers", required=True, expected_type=int, min_value=1)])
        bus = ConfigBus(validator=validator)
        with self.assertRaises(ConfigValidationError):
            bus.reload([ConfigSource("kv", "kv", "workers=true\n")])
        self.assertEqual(bus.version, 0)


if __name__ == "__main__":
    unittest.main()
