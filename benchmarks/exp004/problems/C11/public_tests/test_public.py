import unittest

from c11_lru_cache import CacheService, LRUCache


class TestPublicLRUCache(unittest.TestCase):
    def test_basic_eviction_at_capacity(self) -> None:
        cache = LRUCache(2)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.put("c", 3)
        self.assertNotIn("a", cache)
        self.assertEqual(cache.get("b"), 2)
        self.assertEqual(cache.get("c"), 3)

    def test_read_refreshes_recency_before_eviction(self) -> None:
        cache = LRUCache(2)
        cache.put("a", 1)
        cache.put("b", 2)
        self.assertEqual(cache.get("a"), 1)
        cache.put("c", 3)
        self.assertIn("a", cache)
        self.assertNotIn("b", cache)
        self.assertEqual(cache.keys(), ["a", "c"])

    def test_zero_capacity_does_not_crash(self) -> None:
        service = CacheService(0)
        service.set("k", "v")
        self.assertEqual(service.get_or_default("k", "fallback"), "fallback")
        self.assertEqual(service.snapshot()["size"], 0)

    def test_service_fetch_caches_loaded_value(self) -> None:
        service = CacheService(2)
        calls = 0

        def load() -> int:
            nonlocal calls
            calls += 1
            return 42

        self.assertEqual(service.fetch("answer", load), 42)
        self.assertEqual(service.fetch("answer", load), 42)
        self.assertEqual(calls, 1)
        snap = service.snapshot()
        self.assertEqual(snap["hits"], 1)
        self.assertEqual(snap["misses"], 1)


if __name__ == "__main__":
    unittest.main()
