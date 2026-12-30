"""Hidden tests for c06_event_bus."""

from __future__ import annotations

import unittest

from c06_event_bus import EventBus, SubscriptionRegistry


class TestEventBusHidden(unittest.TestCase):
    def test_duplicate_subscription_is_idempotent_and_preserves_order(self) -> None:
        bus = EventBus()
        calls: list[str] = []

        self.assertTrue(bus.subscribe("jobs", "first", lambda p: calls.append(f"first:{p}")))
        self.assertTrue(bus.subscribe("jobs", "second", lambda p: calls.append(f"second:{p}")))
        # Re-subscribing "first" with another callback must be idempotent
        self.assertFalse(bus.subscribe("jobs", "first", lambda p: calls.append(f"replaced:{p}")))

        self.assertEqual(bus.subscribers("jobs"), ["first", "second"])
        report = bus.publish("jobs", 1)
        self.assertEqual(report.attempted, 2)
        self.assertEqual(report.delivered, 2)
        self.assertEqual(calls, ["first:1", "second:1"])

    def test_self_unsubscribe_during_broadcast_does_not_skip_next_subscriber(self) -> None:
        bus = EventBus()
        calls: list[str] = []

        def self_removing(payload: object) -> None:
            calls.append(f"s1:{payload}")
            bus.unsubscribe("events", "s1")

        bus.subscribe("events", "s1", self_removing)
        bus.subscribe("events", "s2", lambda p: calls.append(f"s2:{p}"))
        bus.subscribe("events", "s3", lambda p: calls.append(f"s3:{p}"))

        r1 = bus.publish("events", "m1")
        self.assertEqual((r1.attempted, r1.delivered), (3, 3))
        self.assertEqual(calls, ["s1:m1", "s2:m1", "s3:m1"])

        calls.clear()
        r2 = bus.publish("events", "m2")
        self.assertEqual((r2.attempted, r2.delivered), (2, 2))
        self.assertEqual(calls, ["s2:m2", "s3:m2"])

    def test_subscribe_and_unsubscribe_other_inside_callback_apply_next_broadcast(self) -> None:
        bus = EventBus()
        calls: list[str] = []

        def mutator(payload: object) -> None:
            calls.append(f"s1:{payload}")
            bus.unsubscribe("feed", "s2")
            bus.subscribe("feed", "s3", lambda p: calls.append(f"s3:{p}"))

        bus.subscribe("feed", "s1", mutator)
        bus.subscribe("feed", "s2", lambda p: calls.append(f"s2:{p}"))

        r1 = bus.publish("feed", "round1")
        self.assertEqual(r1.attempted, 2)
        self.assertEqual(calls, ["s1:round1", "s2:round1"])

        calls.clear()
        r2 = bus.publish("feed", "round2")
        self.assertEqual(r2.attempted, 2)
        self.assertEqual(calls, ["s1:round2", "s3:round2"])

    def test_callback_exception_is_recorded_and_dispatch_continues(self) -> None:
        bus = EventBus()
        calls: list[str] = []

        def broken(_payload: object) -> None:
            calls.append("bad")
            raise RuntimeError("boom")

        bus.subscribe("metrics", "a", lambda p: calls.append(f"a:{p}"))
        bus.subscribe("metrics", "bad", broken)
        bus.subscribe("metrics", "c", lambda p: calls.append(f"c:{p}"))

        report = bus.publish("metrics", 42)
        self.assertEqual(report.attempted, 3)
        self.assertEqual(report.delivered, 2)
        self.assertEqual(len(report.errors), 1)
        err = report.errors[0]
        self.assertEqual(err.topic, "metrics")
        self.assertEqual(err.subscriber_id, "bad")
        self.assertEqual(err.error_type, "RuntimeError")
        self.assertEqual(err.message, "boom")
        self.assertEqual(calls, ["a:42", "bad", "c:42"])

    def test_topics_are_isolated_even_with_same_subscriber_id(self) -> None:
        bus = EventBus()
        log_a: list[object] = []
        log_b: list[object] = []

        bus.subscribe("alpha", "worker", log_a.append)
        bus.subscribe("beta", "worker", log_b.append)

        self.assertEqual(bus.topics(), ["alpha", "beta"])
        bus.publish("alpha", "only-a")
        self.assertEqual(log_a, ["only-a"])
        self.assertEqual(log_b, [])

        self.assertTrue(bus.unsubscribe("alpha", "worker"))
        self.assertEqual(bus.topics(), ["beta"])
        bus.publish("beta", "only-b")
        self.assertEqual(log_b, ["only-b"])

    def test_validation_errors_and_registry_snapshot_immutability(self) -> None:
        registry = SubscriptionRegistry()
        bus = EventBus(registry=registry)

        with self.assertRaises(ValueError):
            bus.subscribe("   ", "s1", lambda _: None)
        with self.assertRaises(ValueError):
            bus.subscribe("t1", "", lambda _: None)
        with self.assertRaises(TypeError):
            bus.subscribe(123, "s1", lambda _: None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            bus.subscribe("t1", "s1", "not-callable")  # type: ignore[arg-type]

        bus.subscribe("t1", "s1", lambda _: None)
        snap = registry.snapshot("t1")
        self.assertIsInstance(snap, tuple)
        listed = bus.subscribers("t1")
        listed.append("injected")
        self.assertEqual(bus.subscribers("t1"), ["s1"])

    def test_re_subscribe_after_unsubscribe_appends_to_end(self) -> None:
        bus = EventBus()
        order: list[str] = []

        bus.subscribe("chat", "u1", lambda p: order.append(f"u1:{p}"))
        bus.subscribe("chat", "u2", lambda p: order.append(f"u2:{p}"))
        self.assertTrue(bus.unsubscribe("chat", "u1"))
        self.assertTrue(bus.subscribe("chat", "u1", lambda p: order.append(f"u1_new:{p}")))

        bus.publish("chat", "hi")
        self.assertEqual(order, ["u2:hi", "u1_new:hi"])


if __name__ == "__main__":
    unittest.main()
