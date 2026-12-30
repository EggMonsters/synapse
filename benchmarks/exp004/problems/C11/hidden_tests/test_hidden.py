import unittest

from c11_lru_cache import CacheService, LRUCache, MISSING


class TestHiddenLRUCache(unittest.TestCase):
    def test_lookup_and_get_refresh_order(self) -> None:
        cache = LRUCache(3)
        cache.put("k1", 10)
        cache.put("k2", 20)
        cache.put("k3", 30)

        self.assertEqual(cache.lookup("k1"), (True, 10))
        self.assertEqual(cache.keys(), ["k2", "k3", "k1"])

        self.assertEqual(cache.get("k2"), 20)
        self.assertEqual(cache.keys(), ["k3", "k1", "k2"])

        cache.put("k4", 40)
        self.assertNotIn("k3", cache)
        self.assertEqual(cache.keys(), ["k1", "k2", "k4"])

    def test_update_existing_key_refreshes_recency(self) -> None:
        cache = LRUCache(2)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.put("a", 10)
        self.assertEqual(cache.keys(), ["b", "a"])

        cache.put("c", 3)
        self.assertIn("a", cache)
        self.assertEqual(cache.get("a"), 10)
        self.assertNotIn("b", cache)

    def test_zero_capacity_never_stores_across_operations(self) -> None:
        cache = LRUCache(0)
        cache.put("a", 1)
        cache.put("b", None)
        self.assertEqual(len(cache), 0)
        self.assertEqual(cache.keys(), [])
        self.assertNotIn("a", cache)
        self.assertEqual(cache.lookup("a"), (False, MISSING))

        service = CacheService(0)
        calls = 0

        def loader() -> str:
            nonlocal calls
            calls += 1
            return f"v{calls}"

        self.assertEqual(service.fetch("x", loader), "v1")
        self.assertEqual(service.fetch("x", loader), "v2")
        self.assertEqual(calls, 2)
        snap = service.snapshot()
        self.assertEqual(snap["size"], 0)
        self.assertEqual(snap["hits"], 0)
        self.assertEqual(snap["misses"], 2)

    def test_negative_and_invalid_capacity_rejected(self) -> None:
        with self.assertRaises(ValueError):
            LRUCache(-1)
        with self.assertRaises(ValueError):
            CacheService(-5)
        with self.assertRaises(TypeError):
            LRUCache(True)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            LRUCache(1.5)  # type: ignore[arg-type]

    def test_cached_none_distinguished_from_miss(self) -> None:
        cache = LRUCache(2)
        cache.put("empty", None)
        self.assertIn("empty", cache)
        self.assertEqual(cache.lookup("empty"), (True, None))
        self.assertIsNone(cache.get("empty", default="sentinel"))
        self.assertEqual(cache.get("absent", default="sentinel"), "sentinel")

        service = CacheService(2)
        service.set("nullable", None)
        self.assertIsNone(service.get_or_default("nullable", default="fallback"))

        loader_calls = 0

        def loader() -> str:
            nonlocal loader_calls
            loader_calls += 1
            return "reloaded"

        self.assertIsNone(service.fetch("nullable", loader=loader))
        self.assertEqual(loader_calls, 0)
        snap = service.snapshot()
        self.assertEqual(snap["hits"], 2)
        self.assertEqual(snap["misses"], 0)

    def test_falsy_values_cached_and_counted_as_hits(self) -> None:
        service = CacheService(4)
        for key, value in [("zero", 0), ("empty_str", ""), ("flag", False), ("empty_list", [])]:
            service.set(key, value)
            self.assertEqual(service.get_or_default(key, "miss"), value)
        snap = service.snapshot()
        self.assertEqual(snap["hits"], 4)
        self.assertEqual(snap["misses"], 0)

    def test_delete_and_missing_fetch_without_loader(self) -> None:
        service = CacheService(2)
        service.set("a", 1)
        self.assertTrue(service.delete("a"))
        self.assertFalse(service.delete("a"))
        with self.assertRaises(KeyError):
            service.fetch("a")
        self.assertEqual(service.snapshot()["misses"], 1)

    def test_cross_module_interleaved_workflow(self) -> None:
        service = CacheService(2)
        service.set("k1", None)
        service.set("k2", 2)
        self.assertIsNone(service.get_or_default("k1", "default"))
        service.set("k3", 3)

        snap = service.snapshot()
        self.assertEqual(snap["keys"], ["k1", "k3"])
        self.assertEqual(snap["size"], 2)
        self.assertEqual(service.get_or_default("k2", "gone"), "gone")
        self.assertEqual(service.snapshot()["hits"], 1)
        self.assertEqual(service.snapshot()["misses"], 1)


if __name__ == "__main__":
    unittest.main()
