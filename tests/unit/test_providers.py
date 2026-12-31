"""Integration tests for provider configuration, DPAPI secrets, and chat adapters."""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import synapse_core.providers.adapter as adapter_mod
import synapse_core.providers.config as providers
import synapse_core.scheduling.judge as judge_mod
from synapse_core.core.engine import Engine


class ProviderIntegrationTest(unittest.TestCase):
    def _save_provider(self, db, **data):
        before = set(providers.load(db)["custom"])
        providers.change(db, "save", data)
        after = set(providers.load(db)["custom"])
        return next(iter(after - before))

    def test_independent_worker_and_judge_switching(self):
        with TemporaryDirectory() as tmp:
            engine = Engine(Path(tmp) / "test.db")
            with engine.connect(True) as db:
                worker_id = self._save_provider(
                    db, name="Worker A", protocol="chat",
                    url="http://127.0.0.1:9001/v1", model="model-a", effort=True,
                )
                judge_id = self._save_provider(
                    db, name="Judge B", protocol="chat",
                    url="http://127.0.0.1:9002/v1", model="model-b", effort=False,
                )

                providers.change(db, "select", {"worker": worker_id})
                cfg = providers.load(db)
                self.assertEqual(cfg["worker"], worker_id)
                self.assertEqual(cfg["judge"], "jev")

                providers.change(db, "select", {"judge": judge_id, "mode": "async"})
                cfg = providers.load(db)
                self.assertEqual(cfg["worker"], worker_id)
                self.assertEqual(cfg["judge"], judge_id)

                with self.assertRaises(ValueError):
                    providers.change(db, "select", {"worker": "jev"})
                with self.assertRaises(ValueError):
                    providers.change(db, "delete", {"id": worker_id})
                with self.assertRaises(ValueError):
                    providers.change(db, "delete", {"id": judge_id})

                providers.change(db, "select", {"worker": "local", "judge": "jev"})
                providers.change(db, "delete", {"id": worker_id})
                providers.change(db, "delete", {"id": judge_id})

                # Deleting a previously selected custom judge while in rules mode succeeds and resets judge.
                judge_c = self._save_provider(
                    db, name="Judge C", protocol="chat",
                    url="http://127.0.0.1:9003/v1", model="model-c", effort=False,
                )
                providers.change(db, "select", {"judge": judge_c, "mode": "async"})
                providers.change(db, "select", {"mode": "rules"})
                providers.change(db, "delete", {"id": judge_c})
                cfg = providers.load(db)
                self.assertEqual(cfg["judge"], "jev")
                self.assertEqual(cfg["custom"], {})
                pub_ids = {p["id"] for p in providers.public(cfg)["providers"]}
                self.assertNotIn(worker_id, pub_ids)
                self.assertNotIn(judge_id, pub_ids)
                self.assertNotIn(judge_c, pub_ids)

    def test_notify_providers_changed_updates_engine_info(self):
        with TemporaryDirectory() as tmp:
            engine = Engine(Path(tmp) / "test.db")
            with engine.connect(True) as db:
                pid = self._save_provider(
                    db, name="Worker X", protocol="chat",
                    url="http://127.0.0.1:9010/v1", model="model-x", effort=False,
                )
                providers.change(db, "select", {"worker": pid, "mode": "rules"})
            engine.notify_providers_changed()
            self.assertEqual(engine.info["id"], "model-x")
            self.assertEqual(engine.info["url"], "http://127.0.0.1:9010/v1")
            self.assertFalse(engine.info["effort"])
            self.assertFalse(engine.jev)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI only")
    def test_secret_dpapi_and_url_change_guard(self):
        fake_key = "sk-fake-dpapi-key-12345"
        with TemporaryDirectory() as tmp:
            engine = Engine(Path(tmp) / "test.db")
            with engine.connect(True) as db:
                pid = self._save_provider(
                    db, name="Secret Chat", protocol="chat",
                    url="http://127.0.0.1:9001/v1", model="m1", key=fake_key,
                )
                cfg = providers.load(db)
                stored_secret = cfg["custom"][pid]["secret"]
                self.assertTrue(stored_secret)
                self.assertNotEqual(stored_secret, fake_key)

                pub = providers.public(cfg)
                self.assertNotIn(fake_key, json.dumps(pub))
                entry = next(p for p in pub["providers"] if p["id"] == pid)
                self.assertTrue(entry["has_key"])
                self.assertNotIn("secret", entry)
                self.assertNotIn("key", entry)

                resolved = providers.resolve(cfg, pid)
                self.assertEqual(resolved["key"], fake_key)
                self.assertNotIn("secret", resolved)

                with self.assertRaises(ValueError):
                    providers.change(db, "save", {
                        "id": pid, "name": "Secret Chat", "protocol": "chat",
                        "url": "http://127.0.0.1:9002/v1", "model": "m1",
                    })

                providers.change(db, "save", {
                    "id": pid, "name": "Secret Chat Renamed", "protocol": "chat",
                    "url": "http://127.0.0.1:9001/v1", "model": "m1",
                })
                self.assertEqual(providers.resolve(providers.load(db), pid)["key"], fake_key)

                providers.change(db, "save", {
                    "id": pid, "name": "Secret Chat Moved", "protocol": "chat",
                    "url": "http://127.0.0.1:9002/v1", "model": "m1", "clear_key": True,
                })
                cfg = providers.load(db)
                entry = next(p for p in providers.public(cfg)["providers"] if p["id"] == pid)
                self.assertFalse(entry["has_key"])
                self.assertEqual(providers.resolve(cfg, pid)["key"], "")

    def test_local_http_decision_and_chat_without_effort(self):
        captured = []
        reply = {"choices": [{"message": {"content": "fix"}}], "usage": {"total_tokens": 8}}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                captured.append((self.path, payload))
                body = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]

        with TemporaryDirectory() as tmp:
            engine = Engine(Path(tmp) / "test.db")
            with engine.connect(True) as db:
                pid = self._save_provider(
                    db, name="Loopback Chat", protocol="chat",
                    url=f"http://127.0.0.1:{port}/v1", model="local-test", effort=False,
                )
                provider = providers.resolve(providers.load(db), pid)

        result = judge_mod.decision("Fix a parser bug", 5, provider)
        self.assertIsInstance(result, tuple)
        self.assertEqual(len(result), 3)
        kind, confidence, tokens = result
        self.assertEqual(kind, "fix")
        self.assertIsNone(confidence)  # Chat labels do not supply calibrated probabilities.
        self.assertEqual(tokens, 8)

        response = adapter_mod.chat(provider, [{"role": "user", "content": "hi"}], "low", 64, 5)
        self.assertEqual(response["choices"][0]["message"]["content"], "fix")
        path, payload = captured[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(payload["model"], "local-test")
        self.assertEqual(payload["max_tokens"], 64)
        self.assertNotIn("reasoning_effort", payload)


if __name__ == "__main__":
    unittest.main()
