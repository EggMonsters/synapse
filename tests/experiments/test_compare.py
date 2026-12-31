"""Exercise the benchmark CLI workload without contacting any model endpoint."""

import os
import unittest
from unittest.mock import patch

import experiments.benchmarks.compare as compare
import synapse_core.providers.http as http_mod


class CompareTests(unittest.TestCase):
    def test_local_endpoints_require_http_loopback(self):
        for url in ("http://127.0.0.1:1234/v1", "https://[::1]/v1", "http://localhost"):
            compare.ensure_loopback("test", url)
        for url in ("file://localhost/data", "//localhost", "https://example.org", "http://[::1"):
            with self.subTest(url=url), self.assertRaises(SystemExit):
                compare.ensure_loopback("test", url)

    def test_local_stress_reads_implementations_and_reuses_first_result(self):
        requests = []

        def offline(url, body=None, timeout=5, key=""):
            if url.endswith("/models"):
                return {"data": [{"id": "offline", "context_window": 16384}]}
            self.assertTrue(url.endswith("/chat/completions"))
            requests.append(body)
            return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

        env = {**os.environ, "SYNAPSE_MODEL": "offline", "SYNAPSE_MODEL_URL": "http://127.0.0.1:1/v1"}
        with (
            patch.object(os, "environ", env),
            patch.object(compare, "JEV", ""),
            patch.object(compare, "MODE_TIMEOUT", 15),
            patch.object(compare, "POLL_INTERVAL", 0.02),
            patch.object(http_mod, "request_json", side_effect=offline),
        ):
            report = compare.run_local_stress()

        self.assertTrue(report["all_passed"])
        self.assertTrue(report["dag_dependency_respected"])
        self.assertTrue(report["artifact_cache_hit"])
        self.assertEqual(len(report["tasks"]), 6)
        self.assertEqual(len(requests), 5)
        contexts = [req["messages"][0]["content"] for req in requests]
        self.assertTrue(any("self.deps_ready(" in ctx and "self.files_conflict(" in ctx for ctx in contexts))
        self.assertTrue(any("def _score_pool_worker(" in ctx and "score +=" in ctx for ctx in contexts))
        self.assertTrue(any("eng._generate(" in ctx for ctx in contexts))
        self.assertTrue(any(req["max_tokens"] < 4096 for req in requests))
