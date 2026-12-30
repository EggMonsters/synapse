"""Public tests for c06_event_bus."""

from __future__ import annotations

import unittest

from c06_event_bus import EventBus, PublishReport


class TestEventBusPublic(unittest.TestCase):
    def test_subscribe_and_broadcast_in_registration_order(self) -> None:
        bus = EventBus()
        seen: list[tuple[str, str]] = []

        self.assertTrue(bus.subscribe("orders", "sub_a", lambda p: seen.append(("a", p))))
        self.assertTrue(bus.subscribe("orders", "sub_b", lambda p: seen.append(("b", p))))
        self.assertTrue(bus.subscribe("orders", "sub_c", lambda p: seen.append(("c", p))))

        report = bus.publish("orders", "created")
        self.assertIsInstance(report, PublishReport)
        self.assertEqual(report.topic, "orders")
        self.assertEqual(report.attempted, 3)
        self.assertEqual(report.delivered, 3)
        self.assertEqual(report.errors, ())
        self.assertEqual(seen, [("a", "created"), ("b", "created"), ("c", "created")])

    def test_unsubscribe_removes_subscriber(self) -> None:
        bus = EventBus()
        received: list[str] = []

        bus.subscribe("alerts", "s1", lambda p: received.append(f"s1:{p}"))
        bus.subscribe("alerts", "s2", lambda p: received.append(f"s2:{p}"))
        self.assertTrue(bus.unsubscribe("alerts", "s1"))
        self.assertFalse(bus.unsubscribe("alerts", "s1"))

        report = bus.publish("alerts", "ping")
        self.assertEqual(report.attempted, 1)
        self.assertEqual(report.delivered, 1)
        self.assertEqual(received, ["s2:ping"])
        self.assertEqual(bus.subscribers("alerts"), ["s2"])

    def test_publish_to_topic_without_subscribers(self) -> None:
        bus = EventBus()
        report = bus.publish("empty.topic", {"ok": True})
        self.assertEqual(report.topic, "empty.topic")
        self.assertEqual(report.attempted, 0)
        self.assertEqual(report.delivered, 0)
        self.assertEqual(report.errors, ())
        self.assertEqual(bus.topics(), [])


if __name__ == "__main__":
    unittest.main()
