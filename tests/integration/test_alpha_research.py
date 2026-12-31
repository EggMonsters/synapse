"""Deterministic unit tests for alpha_research.py (offline Alpha export + Research Mode)."""

import csv
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import synapse_core.solver as solver
import synapse_core.telemetry.alpha_research as ar
import synapse_core.telemetry.telemetry_core as telemetry

SECRET = "sk-live-SUPERSECRETKEY99887766"
RAW_PROMPT = "RAW_PROMPT_SECRET_TEXT_ABC"
RAW_OUTPUT = "RAW_OUTPUT_SECRET_TEXT_XYZ"
RAW_CONTEXT = "RAW_SOURCE_CODE_def_private_fn"
WIN_PATH = r"C:\Users\Alice Tester\secret_proj\main.py"
POSIX_PATH = "/home/alice/work/secret.py"
FIXED_HW = {"os_name": "Windows 11", "cpu_cores": 16, "ram_gb": 32.0,
            "gpu_name": "RTX 4090", "gpu_vram_gb": 24.0}


def iso(days=0, seconds=0):
    return (datetime.now(timezone.utc) - timedelta(days=days, seconds=seconds)).isoformat(timespec="milliseconds")


def make_db(path=None):
    db = sqlite3.connect(path or ":memory:")
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE tasks (
        id INTEGER PRIMARY KEY, title TEXT, prompt TEXT, project TEXT, kind TEXT, effort TEXT,
        selected TEXT DEFAULT '', model TEXT, status TEXT DEFAULT 'queued', created TEXT, updated TEXT,
        ms INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0, output TEXT DEFAULT '', error TEXT DEFAULT '',
        reason TEXT DEFAULT '', checks TEXT DEFAULT '', lab INTEGER DEFAULT 0, parent INTEGER,
        evidence TEXT DEFAULT '', scored INTEGER DEFAULT 0, worker TEXT DEFAULT 'local',
        judge TEXT DEFAULT 'jev', mode TEXT DEFAULT 'async', revision TEXT DEFAULT 'local',
        prompt_tokens INTEGER, cached_tokens INTEGER, context TEXT DEFAULT '',
        cache_hit INTEGER DEFAULT 0, strategy TEXT DEFAULT 'direct', attempt_no INTEGER DEFAULT 1)""")
    solver.init(db)
    telemetry.init(db)
    ar.init_alpha(db)
    return db


def add_task(db, tid, *, project="MyProj", status="passed", mode="async", created=None,
             ms=1000, tokens=500, error="", prompt=RAW_PROMPT, output=RAW_OUTPUT, **kw):
    ts = created or iso(seconds=100 - tid)
    db.execute(
        """INSERT INTO tasks (id,title,prompt,project,kind,model,status,created,updated,ms,tokens,
           output,error,context,mode,prompt_tokens,cached_tokens,cache_hit,worker,revision,strategy,attempt_no)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (tid, f"title {WIN_PATH}", prompt, project, kw.get("kind", "code"), kw.get("model", "neutrino-2"),
         status, ts, ts, ms, tokens, output, error, RAW_CONTEXT, mode,
         kw.get("prompt_tokens", 100), kw.get("cached_tokens", 40), kw.get("cache_hit", 0),
         kw.get("worker", "local"), kw.get("revision", "local"), kw.get("strategy", "direct"),
         kw.get("attempt_no", 1)))
    return ts


class IdentityTests(unittest.TestCase):
    def test_install_id_random_anonymous_and_stable(self):
        a, b = make_db(), make_db()
        ia = ar.get_alpha_settings(a)["install_id"]
        ib = ar.get_alpha_settings(b)["install_id"]
        self.assertRegex(ia, r"^[0-9a-f]{32}$")
        self.assertNotEqual(ia, ib)
        ar.init_alpha(a)
        self.assertEqual(ar.get_alpha_settings(a)["install_id"], ia)
        for ident in (os.environ.get("USERNAME"), os.environ.get("COMPUTERNAME")):
            if ident and len(ident) > 3:
                self.assertNotIn(ident.lower(), ia)

    def test_settings_defaults_and_install_id_readonly(self):
        db = make_db()
        s = ar.get_alpha_settings(db)
        self.assertEqual((s["tester_alias"], s["collection_enabled"], s["last_export_ts"]), ("", True, ""))
        orig = s["install_id"]
        s = ar.set_alpha_settings(db, {"install_id": "hacked", "tester_alias": "tester-A",
                                       "collection_enabled": False})
        self.assertEqual(s["install_id"], orig)
        self.assertEqual(s["tester_alias"], "tester-A")
        self.assertFalse(s["collection_enabled"])
        with self.assertRaises(ValueError):
            ar.set_alpha_settings(db, {"last_export_ts": "not-a-date"})

    def test_hardware_profile_non_identifying(self):
        hw = ar.hardware_profile()
        self.assertEqual(set(hw), {"os_name", "cpu_cores", "ram_gb", "gpu_name", "gpu_vram_gb"})
        blob = json.dumps(hw).lower()
        for ident in (os.environ.get("USERNAME"), os.environ.get("COMPUTERNAME")):
            if ident and len(ident) > 3:
                self.assertNotIn(ident.lower(), blob)

    def test_hardware_gpu_none_when_nvidia_smi_missing(self):
        with mock.patch("synapse_core.telemetry.alpha_research.subprocess.run", side_effect=FileNotFoundError):
            hw = ar.hardware_profile()
        self.assertIsNone(hw["gpu_name"])
        self.assertIsNone(hw["gpu_vram_gb"])

    def test_hardware_gpu_parsed_without_serial(self):
        fake = mock.Mock(returncode=0, stdout="NVIDIA GeForce RTX 4090, 24564\n")
        with mock.patch("synapse_core.telemetry.alpha_research.subprocess.run", return_value=fake) as run:
            hw = ar.hardware_profile()
        self.assertEqual(hw["gpu_name"], "NVIDIA GeForce RTX 4090")
        self.assertEqual(hw["gpu_vram_gb"], 24.0)
        self.assertNotIn("serial", " ".join(run.call_args[0][0]))
        self.assertEqual(run.call_args[1]["timeout"], 2.0)


class ScrubTests(unittest.TestCase):
    def test_paths_keys_usernames_scrubbed_recursively(self):
        payload = {
            "a": f"error at {WIN_PATH} done",
            "b": [f"see {POSIX_PATH}", "/Users/bob/proj/x.py"],
            "c": {"api_key": SECRET, "note": f"token {SECRET}", "password": "hunter2hunter2"},
            "d": "Authorization: Bearer abcdefghijklmnop123456",
            "e": "ok plain text 123",
        }
        out = json.dumps(ar.scrub_paths_and_pii(payload), ensure_ascii=False)
        for bad in ("Alice Tester", "secret_proj", "alice/work", "/Users/bob", SECRET, "hunter2hunter2",
                    "abcdefghijklmnop123456", "C:\\Users"):
            self.assertNotIn(bad, out)
        self.assertIn("[PATH]", out)
        self.assertIn("ok plain text 123", out)

    def test_local_username_scrubbed(self):
        with mock.patch.object(os, "environ", {**os.environ, "USERNAME": "zorbulon9", "USER": "zorbulon9"}):
            out = ar.scrub_paths_and_pii("hello zorbulon9 and Zorbulon9!")
        self.assertNotIn("orbulon9", out)
        self.assertIn("[USER]", out)

    def test_strip_raw_fields(self):
        out = ar.scrub_paths_and_pii({"prompt": RAW_PROMPT, "output": RAW_OUTPUT, "context": "x", "n": 1},
                                     strip_raw_fields=True)
        self.assertEqual(out, {"n": 1})


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        add_task(self.db, 1, project="Secret Project", status="passed")
        add_task(self.db, 2, status="failed", error=f"AssertionError at {WIN_PATH} key={SECRET}")
        self.db.execute(
            "INSERT INTO attempts (task_id,attempt_no,strategy,worker,model,revision,error_type,status,summary,created,ms,tokens)"
            " VALUES (2,1,'direct','local','neutrino-2','local','assertion','failed',?,?,900,300)",
            (f"fail {WIN_PATH}", iso(seconds=50)))
        telemetry.init(self.db)
        for i in range(3):
            self.db.execute(
                "INSERT INTO telemetry_records (ts,event_type,project,task_id,model,status,duration_ms,input_tokens,"
                "output_tokens,cached_tokens,experiment,strategy_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (iso(seconds=40 - i), "task_execute", f"p {WIN_PATH}", 1, "neutrino-2", "passed", 800,
                 100, 50, 20, "expA", "LOCAL_FIRST"))
        telemetry.save_experiment(self.db, "expA", "bench", {"summary": "ok", "path": WIN_PATH,
                                                             "api_key": SECRET, "prompt": RAW_PROMPT})
        self.db.commit()

    def _export(self, **kw):
        with mock.patch("synapse_core.telemetry.alpha_research.hardware_profile", return_value=dict(FIXED_HW)):
            return ar.export_zip_package(self.db, **kw)

    def test_preview_counts_and_no_raw_leaks(self):
        with mock.patch("synapse_core.telemetry.alpha_research.hardware_profile", return_value=dict(FIXED_HW)):
            pv = ar.preview_export(self.db)
        self.assertEqual(pv["schema_version"], ar.SCHEMA_VERSION)
        self.assertEqual(pv["counts"]["tasks"], 2)
        self.assertEqual(pv["counts"]["attempts"], 1)
        self.assertEqual(pv["counts"]["telemetry"], 3)
        self.assertEqual(pv["counts"]["experiments"], 1)
        self.assertEqual(len(pv["sample_records"]), 3)
        self.assertGreater(pv["estimated_bytes"], 0)
        self.assertEqual(pv["install_id"], ar.get_alpha_settings(self.db)["install_id"])
        blob = json.dumps(pv, ensure_ascii=False)
        for bad in (RAW_PROMPT, RAW_OUTPUT, RAW_CONTEXT, SECRET, "Alice Tester", "Secret Project", "secret_proj"):
            self.assertNotIn(bad, blob)

    def test_zip_structure_checksums_manifest(self):
        fn, data, man = self._export()
        self.assertTrue(fn.endswith(".zip"))
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["manifest.json", "records.csv", "records.json", "summary.json"])
            manifest = json.loads(zf.read("manifest.json"))
            for member, sha in manifest["checksums"].items():
                self.assertEqual(hashlib.sha256(zf.read(member)).hexdigest(), sha)
            csv_raw = zf.read("records.csv")
        self.assertEqual(manifest, json.loads(json.dumps(man)))
        for k in ("schema_version", "framework_version", "strategy_version", "package_id", "install_id",
                  "tester_alias", "created", "filters", "incremental", "hardware", "categories", "counts",
                  "privacy_attestation", "checksums"):
            self.assertIn(k, manifest)
        self.assertEqual(manifest["framework_version"], "2.1.0")
        self.assertEqual(manifest["strategy_version"], "v2.1")
        self.assertTrue(csv_raw.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(csv_raw.decode("utf-8-sig"))))
        self.assertEqual(tuple(rows[0]), ar.CSV_FIELDS)
        self.assertEqual(len(rows) - 1, manifest["counts"]["total_records"])

    def test_zip_contains_no_sensitive_data(self):
        _, data, _ = self._export()
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            blob = " ".join(zf.read(n).decode("utf-8-sig") for n in zf.namelist())
        for bad in (RAW_PROMPT, RAW_OUTPUT, RAW_CONTEXT, SECRET, "Alice Tester", "secret_proj",
                    "Secret Project", "C:\\\\Users", "C:\\Users"):
            self.assertNotIn(bad, blob)
        self.assertIn("proj_", blob)

    def test_category_and_project_filters(self):
        add_task(self.db, 3, project="Other")
        _, _, man = self._export(categories=["tasks"], project="Other")
        self.assertEqual(man["categories"], ["tasks"])
        self.assertEqual(man["counts"]["tasks"], 1)
        self.assertEqual(man["counts"]["telemetry"], 0)
        self.assertNotIn("Other", json.dumps(man["filters"]))
        with self.assertRaises(ValueError):
            ar.preview_export(self.db, categories=["bogus"])

    def test_incremental_export_advances_watermark(self):
        _, _, m1 = self._export(incremental=True)
        self.assertGreater(m1["counts"]["total_records"], 0)
        self.assertNotEqual(ar.get_alpha_settings(self.db)["last_export_ts"], "")
        _, _, m2 = self._export(incremental=True)
        self.assertEqual(m2["counts"]["total_records"], 0)
        add_task(self.db, 10, created=iso())
        self.db.commit()
        _, _, m3 = self._export(incremental=True)
        self.assertEqual(m3["counts"]["tasks"], 1)

    def test_incremental_without_mark_keeps_watermark(self):
        self._export(incremental=True, mark_exported=False)
        self.assertEqual(ar.get_alpha_settings(self.db)["last_export_ts"], "")

    def test_delete_collected_data_keeps_tasks(self):
        self._export(incremental=True)
        res = ar.delete_collected_data(self.db)
        self.assertEqual(res["deleted_telemetry"], 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM telemetry_records").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM experiments").fetchone()[0], 1)
        self.assertEqual(ar.get_alpha_settings(self.db)["last_export_ts"], "")
        res = ar.delete_collected_data(self.db, include_experiments=True)
        self.assertEqual(res["deleted_experiments"], 1)


def build_package(*, install_id, records, package_id=None, hardware=None, framework="2.1.0",
                  tamper=None, extra=None, manifest_patch=None, drop_manifest=False):
    package_id = package_id or hashlib.sha256(os.urandom(8)).hexdigest()[:32]
    records_json = json.dumps({"records": records}).encode()
    summary = b"{}"
    members = {"summary.json": summary, "records.json": records_json}
    manifest = {
        "schema_version": ar.SCHEMA_VERSION, "framework_version": framework, "strategy_version": "v2.1",
        "package_id": package_id, "install_id": install_id, "tester_alias": "t",
        "created": ar.now(), "filters": {}, "counts": {}, "hardware": hardware or dict(FIXED_HW),
        "checksums": {k: hashlib.sha256(v).hexdigest() for k, v in members.items()},
    }
    manifest.update(manifest_patch or {})
    if tamper:
        members[tamper] = members[tamper] + b" "
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if not drop_manifest:
            zf.writestr("manifest.json", json.dumps(manifest))
        for k, v in members.items():
            zf.writestr(k, v)
        for name, content in (extra or {}).items():
            zf.writestr(name, content)
    return buf.getvalue(), package_id


def rec(oid, *, mode="async", status="passed", ts=None, model="neutrino-2", tokens=100, ms=1000,
        tier="local", high_end=0, kind="code", attempts=1, experiment="", **kw):
    r = {"record_type": "task", "original_id": oid, "task_id": oid, "kind": kind, "scheduling_mode": mode,
         "strategy": "direct", "model": model, "worker_tier": tier, "status": status, "ms": ms,
         "tokens": tokens, "prompt_tokens": 100, "cached_tokens": 50, "attempts": attempts,
         "cache_hit": 0, "high_end_ai": high_end, "experiment": experiment,
         "ts": ts or f"2026-01-01T00:00:{oid:02d}.000+00:00"}
    r.update(kw)
    return r


class ResearchStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = ar.ResearchStore(Path(self.tmp.name) / "sub" / "research.sqlite3")

    def test_separate_db_and_schema(self):
        with self.store.connect() as db:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            cols = [r[1] for r in db.execute("PRAGMA table_info(research_records)")]
        self.assertTrue({"packages", "research_records"} <= names)
        self.assertEqual(cols[0], "record_uid")
        self.assertEqual(cols[-1], "raw_json")
        self.assertEqual(len(cols), 28)

    def test_roundtrip_export_import(self):
        db = make_db()
        add_task(db, 1)
        add_task(db, 2, status="failed", error="AssertionError boom")
        db.commit()
        with mock.patch("synapse_core.telemetry.alpha_research.hardware_profile", return_value=dict(FIXED_HW)):
            _, data, man = ar.export_zip_package(db)
        res = self.store.import_zip_bytes(data, "alpha.zip")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["package_id"], man["package_id"])
        self.assertEqual(res["inserted_records"], man["counts"]["total_records"])
        self.assertFalse(res["duplicate_package"])
        pk = self.store.list_packages()
        self.assertEqual(len(pk), 1)
        self.assertEqual(pk[0]["hardware"]["gpu_name"], "RTX 4090")

    def test_rejects_non_zip_empty_and_missing_manifest(self):
        self.assertFalse(self.store.import_zip_bytes(b"not a zip")["ok"])
        self.assertFalse(self.store.import_zip_bytes(b"")["ok"])
        data, _ = build_package(install_id="i1", records=[], drop_manifest=True)
        self.assertIn("manifest", self.store.import_zip_bytes(data)["error"])

    def test_rejects_bad_manifest_and_schema(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", "{not json")
        self.assertFalse(self.store.import_zip_bytes(buf.getvalue())["ok"])
        data, _ = build_package(install_id="i1", records=[], manifest_patch={"schema_version": "v999"})
        res = self.store.import_zip_bytes(data)
        self.assertFalse(res["ok"])
        self.assertIn("schema_version", res["error"])

    def test_rejects_zip_slip_variants(self):
        for name in ("../evil.txt", "/abs/evil.txt", "C:/evil.txt", "sub\\..\\evil.txt", "a/../../evil.txt"):
            data, _ = build_package(install_id="i1", records=[rec(1)], extra={name: "x"})
            res = self.store.import_zip_bytes(data)
            self.assertFalse(res["ok"], name)
            self.assertIn("Zip-Slip", res["error"])
        self.assertEqual(self.store.list_packages(), [])

    def test_rejects_zip_bomb_entries_and_size(self):
        extra = {f"f{i}.txt": "x" for i in range(ar.MAX_ZIP_ENTRIES)}
        data, _ = build_package(install_id="i1", records=[rec(1)], extra=extra)
        self.assertIn("条目数", self.store.import_zip_bytes(data)["error"])
        big = {"big.bin": b"\0" * (ar.MAX_ZIP_UNCOMPRESSED_BYTES + 1024)}
        data, _ = build_package(install_id="i1", records=[rec(1)], extra=big)
        self.assertLess(len(data), 1024 * 1024)
        res = self.store.import_zip_bytes(data)
        self.assertFalse(res["ok"])
        self.assertIn("50 MB", res["error"])

    def test_rejects_checksum_tamper(self):
        for member in ("records.json", "summary.json"):
            data, _ = build_package(install_id="i1", records=[rec(1)], tamper=member)
            res = self.store.import_zip_bytes(data)
            self.assertFalse(res["ok"], member)
            self.assertIn("SHA-256", res["error"])
        self.assertEqual(self.store.list_packages(), [])

    def test_duplicate_package_skipped(self):
        data, pid = build_package(install_id="i1", records=[rec(1), rec(2)])
        r1 = self.store.import_zip_bytes(data)
        r2 = self.store.import_zip_bytes(data)
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual(r1["inserted_records"], 2)
        self.assertTrue(r2["duplicate_package"])
        self.assertEqual(r2["inserted_records"], 0)
        self.assertEqual(len(self.store.list_packages()), 1)

    def test_overlapping_incremental_records_deduped(self):
        d1, _ = build_package(install_id="i1", records=[rec(1), rec(2)])
        d2, _ = build_package(install_id="i1", records=[rec(2), rec(3)])
        r1 = self.store.import_zip_bytes(d1)
        r2 = self.store.import_zip_bytes(d2)
        self.assertEqual((r1["inserted_records"], r1["skipped_duplicates"]), (2, 0))
        self.assertEqual((r2["inserted_records"], r2["skipped_duplicates"]), (1, 1))
        self.assertEqual(self.store.analyze()["overview"]["total_tasks"], 3)
        # Same original_id from a different tester is NOT a duplicate
        d3, _ = build_package(install_id="i2", records=[rec(1)])
        self.assertEqual(self.store.import_zip_bytes(d3)["inserted_records"], 1)

    def test_import_scrubs_malicious_payload(self):
        bad = rec(1, model=f"m {WIN_PATH}", prompt=RAW_PROMPT, output=RAW_OUTPUT, api_key=SECRET)
        data, _ = build_package(install_id="i1", records=[bad])
        self.assertTrue(self.store.import_zip_bytes(data)["ok"])
        with self.store.connect() as db:
            blob = json.dumps([list(r) for r in db.execute("SELECT * FROM research_records")])
        for leak in (RAW_PROMPT, RAW_OUTPUT, SECRET, "Alice Tester"):
            self.assertNotIn(leak, blob)

    def _seed_multi_tester(self):
        hw_a = dict(FIXED_HW)
        hw_b = {"os_name": "Linux 6", "cpu_cores": 8, "ram_gb": 16.0, "gpu_name": "RTX 3060", "gpu_vram_gb": 12.0}
        d1, p1 = build_package(install_id="tester_a", hardware=hw_a, framework="2.1.0", records=[
            rec(1, mode="rules", ms=1000), rec(2, mode="async", ms=2000), rec(3, mode="async", status="failed", ms=3000),
            rec(4, mode="sync", tier="remote", high_end=1, ms=500, kind="review", experiment="expX"),
        ])
        d2, p2 = build_package(install_id="tester_b", hardware=hw_b, framework="2.0.0", records=[
            rec(1, mode="rules", ms=4000, model="other-model"), rec(2, mode="adaptive", ms=1500),
        ])
        self.assertTrue(self.store.import_zip_bytes(d1, "a.zip")["ok"])
        self.assertTrue(self.store.import_zip_bytes(d2, "b.zip")["ok"])
        return p1, p2

    def test_multi_tester_analysis_and_filters(self):
        self._seed_multi_tester()
        a = self.store.analyze()
        self.assertEqual(a["tester_count"], 2)
        self.assertEqual(a["package_count"], 2)
        self.assertEqual(a["overview"]["total_tasks"], 6)
        self.assertEqual(a["overview"]["passed"], 5)
        self.assertEqual(a["overview"]["failed"], 1)
        for m in ("rules", "sync", "async", "adaptive"):
            self.assertIn(m, a["by_scheduling_mode"])
        self.assertEqual(a["by_scheduling_mode"]["rules"]["n"], 2)
        self.assertEqual(a["by_scheduling_mode"]["rules"]["avg_ms"], 2500.0)
        self.assertEqual(a["by_scheduling_mode"]["async"]["pass_rate"], 0.5)
        self.assertEqual(a["overview"]["high_end_ai_calls"]["total"], 1)
        self.assertEqual(a["overview"]["hie_proxy"]["value"], 5.0)
        self.assertEqual(a["overview"]["kv_cache"]["hit_rate"], 0.5)
        self.assertEqual({h["hardware_gpu"] for h in a["by_hardware"]}, {"RTX 4090", "RTX 3060"})
        self.assertEqual({m["model"] for m in a["by_model"]}, {"neutrino-2", "other-model"})
        self.assertEqual(len(a["by_tester"]), 2)
        n = a["comparability_notice"]
        self.assertFalse(n["comparable"])
        self.assertTrue(n["heterogeneous_hardware"] and n["heterogeneous_framework"])
        self.assertTrue(n["message"])

        by_install = self.store.analyze({"install_id": "tester_a"})
        self.assertEqual(by_install["overview"]["total_tasks"], 4)
        self.assertTrue(by_install["comparability_notice"]["comparable"])
        self.assertEqual(by_install["comparability_notice"]["warnings"], [])

        self.assertEqual(self.store.analyze({"gpu": "RTX 3060"})["overview"]["total_tasks"], 2)
        self.assertEqual(self.store.analyze({"model": "other-model"})["overview"]["total_tasks"], 1)
        self.assertEqual(self.store.analyze({"framework_version": "2.0.0"})["overview"]["total_tasks"], 2)
        self.assertEqual(self.store.analyze({"kind": "review"})["overview"]["total_tasks"], 1)
        self.assertEqual(self.store.analyze({"scheduling_mode": "async"})["overview"]["total_tasks"], 2)
        self.assertEqual(self.store.analyze({"experiment": "expX"})["overview"]["total_tasks"], 1)
        self.assertEqual(self.store.analyze({"gpu": "NoSuchGPU"})["overview"]["total_tasks"], 0)

    def test_analyze_empty_store_is_safe(self):
        a = self.store.analyze()
        self.assertEqual(a["overview"]["total_tasks"], 0)
        self.assertIsNone(a["overview"]["pass_rate"])
        self.assertEqual(a["overview"]["kv_cache"]["status"], "unavailable")
        self.assertTrue(a["comparability_notice"]["comparable"])

    def test_delete_package_tester_experiment(self):
        p1, p2 = self._seed_multi_tester()
        res = self.store.delete_experiment("expX")
        self.assertEqual(res["deleted_records"], 1)
        self.assertEqual(self.store.analyze()["overview"]["total_tasks"], 5)
        res = self.store.delete_package(p2)
        self.assertEqual((res["deleted_packages"], res["deleted_records"]), (1, 2))
        res = self.store.delete_tester("tester_a")
        self.assertEqual(res["deleted_packages"], 1)
        self.assertEqual(res["deleted_records"], 3)
        self.assertEqual(self.store.list_packages(), [])
        self.assertEqual(self.store.analyze()["overview"]["total_tasks"], 0)
        with self.assertRaises(ValueError):
            self.store.delete_tester("")

    def test_main_db_untouched_by_research_store(self):
        with closing(make_db(str(Path(self.tmp.name) / "main.sqlite3"))) as main:
            names = {r[0] for r in main.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("research_records", names)
            self.assertNotIn("packages", names)


class AlphaResearchHttpApiTests(unittest.TestCase):
    def test_http_alpha_export_and_research_import_roundtrip(self):
        import base64
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, build_opener, ProxyHandler
        import synapse_core.core.engine as eng_mod
        import synapse

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tasks.sqlite3"
            eng = eng_mod.Engine(db_path)
            with eng.connect(True) as db:
                db.execute(
                    "INSERT INTO tasks (title,prompt,project,kind,effort,model,status,created,updated,ms,tokens,output,mode) "
                    "VALUES ('t1','raw prompt secret','SecretProj','code','low','neutrino-2','passed',?,?,500,120,'raw out','async')",
                    (iso(seconds=10), iso(seconds=5)),
                )
            server = synapse.LocalServer(("127.0.0.1", 0), synapse.Handler)
            server.engine = eng
            port = server.server_port
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            opener = build_opener(ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"
            try:
                def call(path, body=None):
                    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
                    hdrs = {"Content-Type": "application/json"} if raw_body is not None else {}
                    req = Request(base + path, data=raw_body, headers=hdrs, method="POST" if body is not None else "GET")
                    with opener.open(req, timeout=10) as resp:
                        return resp.status, resp.headers.get("Content-Type", ""), resp.read()

                # Static assets served
                st, ct, body = call("/research.js")
                self.assertEqual(st, 200)
                self.assertIn("SynapseResearch", body.decode("utf-8"))
                self.assertIn(b"/api/alpha/export", body)
                self.assertNotIn(b"/api/alpha/upload", body)
                self.assertNotIn(b"upload_url", body)
                st, ct, body = call("/research.css")
                self.assertEqual(st, 200)
                self.assertIn(".rs-root", body.decode("utf-8"))

                # Settings GET + POST
                st, _, raw = call("/api/alpha/settings")
                self.assertEqual(st, 200)
                s0 = json.loads(raw)
                self.assertIn("install_id", s0)
                self.assertIn("hardware", s0)
                self.assertNotIn("upload_url", s0)
                with self.assertRaises(HTTPError) as removed:
                    call("/api/alpha/upload", {})
                self.assertEqual(removed.exception.code, 404)
                removed.exception.close()
                st, _, raw = call("/api/alpha/settings", {"tester_alias": "tester-alpha", "collection_enabled": True})
                self.assertEqual(json.loads(raw)["tester_alias"], "tester-alpha")

                # Preview includes grouped samples + no raw prompt leak
                st, _, raw = call("/api/alpha/preview", {"categories": ["summary", "tasks"], "incremental": False})
                self.assertEqual(st, 200)
                pv = json.loads(raw)
                self.assertEqual(pv["counts"]["tasks"], 1)
                self.assertIn("samples", pv)
                self.assertNotIn("raw prompt secret", raw.decode("utf-8"))

                # Export ZIP
                st, ct, zip_bytes = call("/api/alpha/export", {"categories": ["summary", "tasks"], "incremental": False})
                self.assertEqual(st, 200)
                self.assertEqual(ct, "application/zip")
                self.assertTrue(zip_bytes.startswith(b"PK"))

                # Research import via HTTP
                b64 = base64.b64encode(zip_bytes).decode("ascii")
                st, _, raw = call("/api/research/import", {"filename": "test.zip", "content_base64": b64})
                self.assertEqual(st, 200)
                imp = json.loads(raw)
                self.assertTrue(imp["ok"])
                self.assertEqual(imp["inserted_records"], 1)
                self.assertTrue((Path(tmp) / "research.sqlite3").exists())

                # Packages + analytics
                st, _, raw = call("/api/research/packages")
                self.assertEqual(len(json.loads(raw)["packages"]), 1)
                st, _, raw = call("/api/research/analytics")
                an = json.loads(raw)
                self.assertEqual(an["overview"]["total_tasks"], 1)

                # Delete tester
                st, _, raw = call("/api/research/delete", {"install_id": s0["install_id"]})
                self.assertTrue(json.loads(raw)["ok"])
                st, _, raw = call("/api/research/packages")
                self.assertEqual(json.loads(raw)["packages"], [])
            finally:
                server.shutdown()
                server.server_close()
                eng.stop()


if __name__ == "__main__":
    unittest.main()
