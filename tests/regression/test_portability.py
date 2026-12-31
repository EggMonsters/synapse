"""Offline tests for provider selection, research settings and experiment cost inputs."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import experiments.common.config as ec
import experiments.exp003.deepseek as exp
import synapse_core.cli.client as client
import synapse_core.providers.config as providers
import synapse_core.providers.discovery as discovery_mod
import synapse_core.providers.http as http_mod
import synapse_core.telemetry.alpha_research as ar
from synapse_core.core.engine import Engine


class ModelSelectionTests(unittest.TestCase):
    def _provider(self, model="", context_limit=0):
        return {
            "model": model,
            "url": "https://example.com/api",
            "revision": "rev-1",
            "effort": True,
            "key": "test-key",
            "context_limit": context_limit,
        }

    def _request_data(self, data):
        return {"data": data}

    def test_empty_model_name_selects_unique_model(self):
        provider = self._provider(model="", context_limit=0)
        data = [{"id": "unique-model", "context_window": 4096}]
        with patch.object(http_mod, "request_json", return_value=self._request_data(data)):
            info = discovery_mod.discover(provider)
        self.assertEqual(info["id"], "unique-model")
        self.assertTrue(info["online"])
        self.assertEqual(info["context"], 4096)
        self.assertEqual(info["error"], "")

    def test_empty_model_name_with_multiple_distinct_ids_rejects_and_error_contains_candidates(self):
        provider = self._provider(model="", context_limit=0)
        data = [
            {"id": "alpha-model", "context_window": 1024},
            {"id": "beta-model", "context_length": 2048},
        ]
        with patch.object(http_mod, "request_json", return_value=self._request_data(data)):
            info = discovery_mod.discover(provider)
        self.assertFalse(info["online"])
        self.assertIn("alpha-model", info["error"])
        self.assertIn("beta-model", info["error"])
        self.assertNotEqual(info["id"], "alpha-model")
        self.assertNotEqual(info["id"], "beta-model")

    def test_empty_model_list_reports_offline(self):
        provider = self._provider(model="", context_limit=0)
        with patch.object(http_mod, "request_json", return_value=self._request_data([])):
            info = discovery_mod.discover(provider)
        self.assertFalse(info["online"])
        self.assertTrue(info["error"])
        self.assertEqual(info["context"], 0)

    def test_specified_model_exact_match(self):
        provider = self._provider(model="target-model", context_limit=0)
        data = [
            {"id": "other-model", "context_window": 1024},
            {"id": "target-model", "max_model_len": 8192},
        ]
        with patch.object(http_mod, "request_json", return_value=self._request_data(data)):
            info = discovery_mod.discover(provider)
        self.assertEqual(info["id"], "target-model")
        self.assertTrue(info["online"])
        self.assertEqual(info["context"], 8192)
        self.assertEqual(info["error"], "")

    def test_explicit_context_limit_overrides_detected_context(self):
        provider = self._provider(model="target-model", context_limit=16384)
        data = [{"id": "target-model", "context_window": 8192}]
        with patch.object(http_mod, "request_json", return_value=self._request_data(data)):
            info = discovery_mod.discover(provider)
        self.assertEqual(info["id"], "target-model")
        self.assertTrue(info["online"])
        self.assertEqual(info["context"], 16384)


class OfflineAlphaTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")

    def tearDown(self):
        self.db.close()

    def test_settings_do_not_create_or_save_an_endpoint(self):
        settings = ar.set_alpha_settings(self.db, {"upload_url": "https://example.invalid"})
        self.assertNotIn("upload_url", settings)
        self.assertIsNone(self.db.execute("SELECT 1 FROM alpha_meta WHERE key='upload_url'").fetchone())

    def test_legacy_endpoint_is_ignored_without_resetting_local_settings(self):
        original = ar.set_alpha_settings(self.db, {"tester_alias": "local", "collection_enabled": False})
        self.db.execute("INSERT INTO alpha_meta VALUES ('upload_url', 'https://example.invalid')")
        self.assertEqual(ar.init_alpha(self.db), original)
        self.assertEqual(ar.get_alpha_settings(self.db), original)
        self.assertNotIn("upload_url", original)

    def test_cli_rejects_removed_command_and_setting(self):
        parser = client.build_parser()
        for args in (["alpha", "upload"],
                     ["alpha", "settings", "--upload-url", "https://example.invalid"]):
            with self.subTest(args=args), patch("sys.stderr"), self.assertRaises(SystemExit) as exc:
                parser.parse_args(args)
            self.assertEqual(exc.exception.code, 2)


class PricingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "pricing.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, config):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        return self.path

    def _valid_config(self):
        return {
            "model": "model-a",
            "source": "pricing-source",
            "peak_usd_per_1m": {
                "cache_hit": 1.25,
                "cache_miss": 2.50,
                "output": 3.75
            },
            "offpeak_usd_per_1m": {
                "cache_hit": 0.50,
                "cache_miss": 1.00,
                "output": 1.50
            }
        }

    def test_valid_config(self):
        path = self._write(self._valid_config())
        result = exp.load_pricing(path, "model-a")
        self.assertEqual(result, self._valid_config())

    def test_exp003_preserves_pricing_values_and_historical_upper_bound(self):
        config = self._valid_config()
        config["source"] = " source label "
        rates = config["peak_usd_per_1m"]
        rates.update(cache_hit=1, output=1e300)
        result = exp.load_pricing(self._write(config), "model-a")
        self.assertEqual(result, config)
        self.assertIsInstance(result["peak_usd_per_1m"]["cache_hit"], int)
        for amount in (1e301, 10**350):
            rates["output"] = amount
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                exp.load_pricing(self._write(config), "model-a")

    def test_model_mismatch(self):
        path = self._write(self._valid_config())
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-b")

    def test_bool_value_rejected(self):
        config = self._valid_config()
        config["peak_usd_per_1m"]["cache_hit"] = True
        path = self._write(config)
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")

    def test_negative_value_rejected(self):
        config = self._valid_config()
        config["offpeak_usd_per_1m"]["cache_miss"] = -0.01
        path = self._write(config)
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")

    def test_missing_field_rejected(self):
        config = self._valid_config()
        del config["peak_usd_per_1m"]["output"]
        path = self._write(config)
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")

    def test_missing_period_rejected(self):
        config = self._valid_config()
        del config["offpeak_usd_per_1m"]
        path = self._write(config)
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")

    def test_non_finite_value_rejected(self):
        config = self._valid_config()
        config["peak_usd_per_1m"]["cache_hit"] = float("inf")
        path = self._write(config)
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")

    def test_non_numeric_value_rejected(self):
        config = self._valid_config()
        config["offpeak_usd_per_1m"]["output"] = "1.5"
        path = self._write(config)
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")

    def test_missing_root_field_rejected(self):
        config = self._valid_config()
        del config["source"]
        path = self._write(config)
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")

    def test_root_not_object_rejected(self):
        path = self._write(["model-a"])
        with self.assertRaises(ValueError):
            exp.load_pricing(path, "model-a")


class PortableConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

        env = patch.object(os, "environ", {
            k: v for k, v in os.environ.items() if not k.startswith("SYNAPSE_")
        })
        env.start()
        self.addCleanup(env.stop)
        self.db.execute("CREATE TABLE tasks(status TEXT, worker TEXT, judge TEXT)")
        providers.init(self.db)
        self.cfg = providers.load(self.db)
        self.endpoint = dict(name="demo", protocol="chat", url="http://127.0.0.1:9000/v1", model="model-a")

    def add(self, **kwargs):
        before = set(self.cfg["custom"])
        providers.change(self.db, "save", dict(self.endpoint, **kwargs))
        self.cfg = providers.load(self.db)
        return next(iter(set(self.cfg["custom"]) - before))

    def test_clean_install_has_no_implicit_request(self):
        self.assertEqual(self.cfg["mode"], "rules")
        with patch.object(http_mod, "request_json") as call:
            worker = providers.resolve(self.cfg, "local")
            self.assertFalse(worker["url"] or worker["model"] or worker["effort"])
            self.assertFalse(discovery_mod.discover(worker)["online"])
            self.assertFalse(discovery_mod.judge_online(providers.resolve(self.cfg, "jev")))
            call.assert_not_called()

    def test_existing_install_preserves_custom_endpoints_and_mode(self):
        pid = self.add()
        self.cfg.pop("endpoint_version")
        self.cfg.update(mode="async", worker=pid, pool_mode="pool")
        self.db.execute("UPDATE configuration SET data=?", (json.dumps(self.cfg),))
        providers.init(self.db)
        self.assertEqual(providers.load(self.db), self.cfg)
        self.assertEqual(providers.resolve(self.cfg, pid)["model"], "model-a")
        self.assertTrue(providers.resolve(self.cfg, "local")["effort"])
        self.assertTrue(providers.resolve(self.cfg, "jev")["url"])

    def test_environment_key_is_bound_and_not_persisted(self):
        alias = "SYNAPSE_KEY_TEST"
        os.environ[alias] = "private-test-value"
        os.environ[alias + "_URL"] = self.endpoint["url"]
        pid = self.add(key_env=alias)
        self.assertEqual(providers.resolve(self.cfg, pid)["key"], os.environ[alias])
        self.assertNotIn(os.environ[alias], json.dumps(self.cfg))
        self.assertNotIn(os.environ[alias], json.dumps(providers.public(self.cfg)))
        with patch.object(http_mod, "request_json") as request:
            with self.assertRaises(ValueError):
                providers.list_models(self.cfg, dict(id=pid, url="https://example.com/v1"))
            request.assert_not_called()
        with self.assertRaises(ValueError):
            self.add(key_env="PATH")
        providers.change(self.db, "save", dict(self.endpoint, id=pid, clear_key=True))
        self.assertFalse(providers.resolve(providers.load(self.db), pid)["key"])

    def test_only_explicit_local_history(self):
        self.assertFalse(providers.resolve(self.cfg, "local")["url"])
        pid = self.add()
        self.assertFalse(providers.resolve(self.cfg, pid)["project_memory"])
        pid = self.add(project_memory=True)
        self.assertTrue(providers.resolve(self.cfg, pid)["project_memory"])
        pid = self.add(project_memory=True, url="https://example.com/v1")
        self.assertFalse(providers.resolve(self.cfg, pid)["project_memory"])

    def test_model_catalog_never_requests_completion(self):
        data = dict(self.endpoint, model="")
        with patch.object(http_mod, "request_json", return_value={"data": [
                {"id":"one"}, {"id":"two"}, {"id":"one"}, {"unexpected": True}]}) as req:
            self.assertEqual(providers.list_models(self.cfg, data), {"models":["one", "two"]})
            req.assert_called_once_with(data["url"] + "/models", timeout=5, key="")

    def test_explicit_experiment_target_and_loopback_guard(self):
        pid = self.add(url="https://example.com/v1")
        target = self.add(model="wanted")
        with patch.object(ec, "saved_config", return_value=self.cfg):
            self.assertEqual(exp.exp12.load_cloud_provider(target)[1]["model"], "wanted")
            with self.assertRaises(ValueError):
                exp.exp12.load_cloud_provider("")
            with self.assertRaises(ValueError):
                ec.local_run(pid)
            with self.assertRaises(ValueError):
                ec.local_run(target, pid)
            with sqlite3.connect(":memory:") as isolated:
                providers.init(isolated)
                ec.configure_engine(isolated, self.cfg, target, None, "rules")
                after = providers.load(isolated)
                self.assertEqual(set(after["custom"]), {target})
                self.assertEqual(after["worker"], target)
                self.assertEqual(after["mode"], "rules")

    def test_pricing_mismatch_stops_before_inference(self):
        with patch.object(exp.exp12, "load_cloud_provider", return_value=("a", {"model":"wrong"})), \
                patch.object(exp, "run_group_a_direct") as run:
            with self.assertRaises(ValueError):
                exp.run_exp003("a", exp.ROOT / "benchmarks/pricing.example.json")
            run.assert_not_called()

    def test_custom_cost_per_million(self):
        pricing = {"source":"test", "peak_usd_per_1m":{"cache_hit":1,"cache_miss":2,"output":3},
                   "offpeak_usd_per_1m":{"cache_hit":0,"cache_miss":1,"output":2}}
        totals = {"prompt_tokens":2000000, "cache_hit_tokens":1000000,
                  "cache_miss_tokens":1000000, "completion_tokens":1000000}
        self.assertEqual(exp.compute_cost(totals, pricing)["peak_usd"], 6)
        self.assertEqual(exp.compute_cost(totals, pricing)["offpeak_usd"], 3)


    def test_missing_usage_does_not_turn_into_zero_cost(self):
        with self.assertRaises(ValueError):
            exp.extract_usage({"choices": []})
        usage = exp.extract_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 1}})
        self.assertEqual(usage["cache_miss_tokens"], 10)

    def test_auto_model_reaches_dispatch_and_history(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SYNAPSE_MODEL_URL": self.endpoint["url"]}):
            engine = Engine(Path(tmp) / "test.db")
            engine.submit({"kind": "code", "prompt": "add input validation"})
            def answer(url, body=None, timeout=5, key=""):
                if url.endswith("/models"):
                    return {"data": [{"id": "solo"}]}
                self.assertTrue(url.endswith("/chat/completions"))
                self.assertEqual(body["model"], "solo")
                self.assertNotIn("reasoning_effort", body)
                return {"choices": [{"message": {"content": "done"}}]}
            with patch.object(http_mod, "request_json", side_effect=answer):
                engine.execute(engine.claim())
            task = engine.state()["tasks"][0]
            self.assertEqual((task["status"], task["model"]), ("review", "solo"))

    def test_loopback_history_opt_in_is_honored_by_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = Engine(Path(tmp) / "test.db")
            with engine.connect(True) as db:
                providers.change(db, "save", dict(self.endpoint, project_memory=True))
                pid = next(iter(providers.load(db)["custom"]))
                providers.change(db, "select", {"worker": pid})
            engine.submit({"kind": "code", "project": "demo", "prompt": "validate input"})
            with patch("synapse_core.context.memory.recall", return_value="previous work") as recall, \
                    patch("synapse_core.providers.adapter.generate", return_value=dict(output="done", tokens=1, ms=1, error="")):
                engine.execute(engine.claim())
                recall.assert_called_once()
