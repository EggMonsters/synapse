"""Unit tests for perf_monitor.py (hardware lazy sampling, HTTP APM, task stage APM)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import synapse_core.telemetry.perf_monitor as perf_monitor
from synapse_core.telemetry.perf_monitor import (
    PerfMonitor,
    TTFT_NON_STREAM_NOTE,
    compute_cpu_pct_proc_stat,
    compute_cpu_pct_win32,
    parse_nvidia_smi_output,
    parse_proc_meminfo,
    parse_proc_stat,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class TestParsersAndFormulas(unittest.TestCase):
    def test_win32_cpu_formula(self) -> None:
        # delta_idle=250, delta_kernel=600 (includes idle), delta_user=400 -> total=1000 -> busy=75%
        pct = compute_cpu_pct_win32((1000, 2000, 1000), (1250, 2600, 1400))
        self.assertEqual(pct, 75.0)
        # Zero total delta returns None instead of ZeroDivisionError
        self.assertIsNone(compute_cpu_pct_win32((100, 200, 300), (100, 200, 300)))
        # Clamping bounds [0.0, 100.0]
        self.assertEqual(compute_cpu_pct_win32((0, 0, 0), (1200, 1000, 0)), 0.0)
        self.assertEqual(compute_cpu_pct_win32((500, 1000, 0), (400, 2000, 0)), 100.0)

    def test_proc_stat_parse_and_delta(self) -> None:
        sample1 = "cpu  100 10 40 800 50 0 0 0 0 0\ncpu0 50 5 20 400 25 0 0 0 0 0\n"
        sample2 = "cpu  250 10 90 1400 50 0 0 0 0 0\ncpu0 125 5 45 700 25 0 0 0 0 0\n"
        t1 = parse_proc_stat(sample1)
        t2 = parse_proc_stat(sample2)
        self.assertEqual(t1, (850, 1000))
        self.assertEqual(t2, (1450, 1800))
        # delta_idle = 600, delta_total = 800 -> busy = 25.0%
        self.assertEqual(compute_cpu_pct_proc_stat(t1, t2), 25.0)
        self.assertIsNone(parse_proc_stat("intr 123 456\n"))

    def test_proc_meminfo_parse_with_and_without_available(self) -> None:
        text_avail = (
            "MemTotal:       16777216 kB\n"
            "MemFree:         2097152 kB\n"
            "MemAvailable:    6291456 kB\n"
        )
        ram = parse_proc_meminfo(text_avail)
        self.assertIsNotNone(ram)
        self.assertEqual(ram["ram_total_mb"], 16384.0)
        self.assertEqual(ram["ram_available_mb"], 6144.0)
        self.assertEqual(ram["ram_used_mb"], 10240.0)
        self.assertEqual(ram["ram_pct"], 62.5)

        text_fallback = (
            "MemTotal:       8388608 kB\n"
            "MemFree:        1048576 kB\n"
            "Buffers:         524288 kB\n"
            "Cached:          524288 kB\n"
        )
        ram2 = parse_proc_meminfo(text_fallback)
        self.assertIsNotNone(ram2)
        self.assertEqual(ram2["ram_total_mb"], 8192.0)
        self.assertEqual(ram2["ram_available_mb"], 2048.0)
        self.assertEqual(ram2["ram_used_mb"], 6144.0)
        self.assertEqual(ram2["ram_pct"], 75.0)

        self.assertIsNone(parse_proc_meminfo("Invalid: data\n"))

    def test_nvidia_smi_output_parsing(self) -> None:
        raw = "NVIDIA GeForce RTX 4060 Laptop GPU, 42, 2048, 8192, 55.25, 64\n"
        gpu = parse_nvidia_smi_output(raw)
        self.assertTrue(gpu["available"])
        self.assertEqual(gpu["gpu_name"], "NVIDIA GeForce RTX 4060 Laptop GPU")
        self.assertEqual(gpu["gpu_util_pct"], 42.0)
        self.assertEqual(gpu["vram_used_mb"], 2048.0)
        self.assertEqual(gpu["vram_total_mb"], 8192.0)
        self.assertEqual(gpu["vram_pct"], 25.0)
        self.assertEqual(gpu["power_w"], 55.25)
        self.assertEqual(gpu["temp_c"], 64.0)
        self.assertEqual(gpu["source"], "nvidia_smi")

        # Partial [N/A] metrics should parse without failing
        partial = "NVIDIA Tesla T4, 15, 1024, 16384, [N/A], [Not Supported]\n"
        gpu2 = parse_nvidia_smi_output(partial)
        self.assertTrue(gpu2["available"])
        self.assertEqual(gpu2["gpu_name"], "NVIDIA Tesla T4")
        self.assertEqual(gpu2["gpu_util_pct"], 15.0)
        self.assertIsNone(gpu2["power_w"])
        self.assertIsNone(gpu2["temp_c"])

        # Empty or malformed output degrades gracefully
        bad = parse_nvidia_smi_output("")
        self.assertFalse(bad["available"])
        self.assertIsNone(bad["gpu_name"])
        bad2 = parse_nvidia_smi_output("garbage line without enough commas")
        self.assertFalse(bad2["available"])


class TestNvidiaSmiSubprocess(unittest.TestCase):
    def test_missing_binary_and_timeout_graceful_fallback(self) -> None:
        with mock.patch("synapse_core.telemetry.perf_monitor.subprocess.run", side_effect=FileNotFoundError("no nvidia-smi")):
            gpu = perf_monitor._default_gpu_reader()
        self.assertFalse(gpu["available"])
        self.assertIsNone(gpu["gpu_util_pct"])
        self.assertIn("not found", gpu["error"])

        with mock.patch(
            "synapse_core.telemetry.perf_monitor.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="nvidia-smi", timeout=2),
        ):
            gpu_to = perf_monitor._default_gpu_reader()
        self.assertFalse(gpu_to["available"])
        self.assertIn("timed out", gpu_to["error"])

    def test_windows_create_no_window_and_nonzero_exit(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["nvidia-smi"],
            returncode=0,
            stdout="RTX 4090, 88, 12288, 24576, 320.5, 71\n",
            stderr="",
        )
        with mock.patch("synapse_core.telemetry.perf_monitor.subprocess.run", return_value=fake_proc) as run_mock:
            gpu = perf_monitor._default_gpu_reader()
        self.assertTrue(gpu["available"])
        self.assertEqual(gpu["vram_pct"], 50.0)
        _, kwargs = run_mock.call_args
        self.assertEqual(kwargs["timeout"], 2.0)
        if sys.platform == "win32":
            self.assertEqual(kwargs.get("creationflags"), subprocess.CREATE_NO_WINDOW)

        err_proc = subprocess.CompletedProcess(
            args=["nvidia-smi"], returncode=9, stdout="", stderr="Driver not loaded\n"
        )
        with mock.patch("synapse_core.telemetry.perf_monitor.subprocess.run", return_value=err_proc):
            gpu_err = perf_monitor._default_gpu_reader()
        self.assertFalse(gpu_err["available"])
        self.assertIn("Driver not loaded", gpu_err["error"])


class TestHardwareLazySamplingAndBuffers(unittest.TestCase):
    def test_real_local_smoke_and_json_serializable(self) -> None:
        threads_before = threading.active_count()
        monitor = PerfMonitor(hw_ttl=1.5, gpu_ttl=2.5)
        self.assertEqual(threading.active_count(), threads_before)

        # sample_hw=False should not trigger sampling
        cold = monitor.snapshot(sample_hw=False)
        self.assertFalse(cold["hardware"]["sampled"])
        self.assertEqual(cold["history"], [])

        # First real sample
        snap1 = monitor.snapshot(sample_hw=True, extra={"queue_summary": {"ready": 0}})
        self.assertTrue(snap1["hardware"]["sampled"])
        self.assertEqual(len(snap1["history"]), 1)
        self.assertGreater(snap1["hardware"]["cpu_cores"] or 0, 0)
        if sys.platform == "win32":
            self.assertEqual(snap1["hardware"]["cpu_source"], "win32_ctypes")
            self.assertEqual(snap1["hardware"]["source"], "win32_ctypes")
            self.assertGreater(snap1["hardware"]["ram_total_mb"], 0)
            self.assertGreaterEqual(snap1["hardware"]["ram_pct"], 0.0)
            self.assertLessEqual(snap1["hardware"]["ram_pct"], 100.0)

        # Wait briefly so OS CPU ticks advance, then force a second sample
        time.sleep(0.05)
        hw2 = monitor.sample_hardware(force=True)
        if hw2["cpu_pct"] is not None:
            self.assertGreaterEqual(hw2["cpu_pct"], 0.0)
            self.assertLessEqual(hw2["cpu_pct"], 100.0)

        # Required top-level & GPU schema fields exist and serialize cleanly to JSON
        snap2 = monitor.snapshot(sample_hw=False, extra={"tag": "smoke"})
        for key in ("ts", "hardware", "history", "http_apm", "task_apm", "extra"):
            self.assertIn(key, snap2)
        gpu = snap2["hardware"]["gpu"]
        for gkey in (
            "available",
            "gpu_name",
            "gpu_util_pct",
            "vram_used_mb",
            "vram_total_mb",
            "vram_pct",
            "power_w",
            "temp_c",
        ):
            self.assertIn(gkey, gpu)
        encoded = json.dumps(snap2, ensure_ascii=False)
        self.assertIsInstance(encoded, str)
        self.assertEqual(snap2["extra"], {"tag": "smoke"})
        self.assertEqual(threading.active_count(), threads_before)

    def test_hw_and_gpu_ttl_caching_with_mock_readers(self) -> None:
        clk = _FakeClock(100.0)
        wall = _FakeClock(1700000000.0)
        cpu_samples = [
            ("win32_ctypes", (1000, 2000, 1000)),
            ("win32_ctypes", (1400, 2600, 1400)),  # delta_idle=400, total=1000 -> 60.0%
            ("win32_ctypes", (2200, 3600, 1400)),  # delta_idle=800, total=1000 -> 20.0%
        ]
        cpu_calls = 0
        ram_calls = 0
        gpu_calls = 0

        def cpu_reader():
            nonlocal cpu_calls
            idx = min(cpu_calls, len(cpu_samples) - 1)
            cpu_calls += 1
            return cpu_samples[idx]

        def ram_reader():
            nonlocal ram_calls
            ram_calls += 1
            return (
                "win32_ctypes",
                {
                    "ram_used_mb": 8192.0,
                    "ram_total_mb": 16384.0,
                    "ram_available_mb": 8192.0,
                    "ram_pct": 50.0,
                },
            )

        def gpu_reader():
            nonlocal gpu_calls
            gpu_calls += 1
            return parse_nvidia_smi_output(f"RTX Mock, {10 * gpu_calls}, 1024, 8192, 40.0, 55\n")

        mon = PerfMonitor(
            hw_ttl=1.5,
            gpu_ttl=2.5,
            clock=clk,
            wall_clock=wall,
            cpu_reader=cpu_reader,
            ram_reader=ram_reader,
            gpu_reader=gpu_reader,
        )

        # t=100.0: first sample establishes CPU baseline (cpu_pct=None), reads RAM & GPU
        hw1 = mon.sample_hardware()
        self.assertIsNone(hw1["cpu_pct"])
        self.assertEqual(hw1["ram_pct"], 50.0)
        self.assertEqual(hw1["gpu"]["gpu_util_pct"], 10.0)
        self.assertEqual((cpu_calls, ram_calls, gpu_calls), (1, 1, 1))

        # t=101.0 (within 1.5s hw_ttl): returns cached without calling readers or appending history
        clk.advance(1.0)
        wall.advance(1.0)
        mon.sample_hardware()
        self.assertEqual((cpu_calls, ram_calls, gpu_calls), (1, 1, 1))
        self.assertEqual(len(mon.snapshot(sample_hw=False)["history"]), 1)

        # t=101.6 (past 1.5s hw_ttl, still within 2.5s gpu_ttl): refreshes CPU & RAM only
        clk.advance(0.6)
        wall.advance(0.6)
        hw2 = mon.sample_hardware()
        self.assertEqual(hw2["cpu_pct"], 60.0)
        self.assertEqual(hw2["gpu"]["gpu_util_pct"], 10.0)  # cached GPU
        self.assertEqual((cpu_calls, ram_calls, gpu_calls), (2, 2, 1))

        # t=103.2 (past 2.5s gpu_ttl too): refreshes CPU, RAM, and GPU
        clk.advance(1.6)
        wall.advance(1.6)
        hw3 = mon.sample_hardware()
        self.assertEqual(hw3["cpu_pct"], 20.0)
        self.assertEqual(hw3["gpu"]["gpu_util_pct"], 20.0)
        self.assertEqual((cpu_calls, ram_calls, gpu_calls), (3, 3, 2))
        self.assertEqual(len(mon.snapshot(sample_hw=False)["history"]), 3)

    def test_ring_buffer_limits(self) -> None:
        clk = _FakeClock(0.0)
        wall = _FakeClock(1700000000.0)
        mon = PerfMonitor(
            hw_ttl=1.5,
            gpu_ttl=2.0,
            clock=clk,
            wall_clock=wall,
            cpu_reader=lambda: ("proc_stat", (100, 200)),
            ram_reader=lambda: ("proc_meminfo", {"ram_used_mb": 100.0, "ram_total_mb": 1000.0, "ram_available_mb": 900.0, "ram_pct": 10.0}),
            gpu_reader=lambda: perf_monitor._unavailable_gpu("none"),
        )

        # History ring buffer maxlen=120
        for _ in range(150):
            clk.advance(2.0)
            wall.advance(2.0)
            mon.sample_hardware()
        snap = mon.snapshot(sample_hw=False)
        self.assertEqual(len(snap["history"]), 120)
        # Chronological order (oldest -> newest)
        self.assertLess(snap["history"][0]["ts"], snap["history"][-1]["ts"])

        # HTTP ring buffer maxlen=200
        for i in range(260):
            mon.record_http("GET", "/api/ping", 200, float(i + 1), 64)
        http_apm = mon.snapshot(sample_hw=False)["http_apm"]
        self.assertEqual(http_apm["total_requests"], 260)
        self.assertEqual(http_apm["window_requests"], 200)

        # Task ring buffer maxlen=100, recent capped at 30 (newest first)
        for i in range(1, 131):
            mon.record_task_stage(
                task_id=i,
                worker="local",
                model="neutrino-2",
                status="passed",
                gen_ms=100.0,
                tokens=50,
            )
        task_apm = mon.snapshot(sample_hw=False)["task_apm"]
        self.assertEqual(task_apm["total_tasks"], 130)
        self.assertEqual(task_apm["window_tasks"], 100)
        self.assertEqual(len(task_apm["recent"]), 30)
        self.assertEqual(task_apm["recent"][0]["task_id"], 130)
        self.assertEqual(task_apm["recent"][-1]["task_id"], 101)


class TestHttpApm(unittest.TestCase):
    def test_percentiles_qps_routes_and_state_304_saved_ratio(self) -> None:
        clk = _FakeClock(500.0)
        wall = _FakeClock(1700000500.0)
        mon = PerfMonitor(clock=clk, wall_clock=wall)

        # Record 1 old request (>60s ago) that should not count in qps_60s
        mon.record_http("POST", "/api/submit", 200, 100.0, 512)
        clk.advance(65.0)
        wall.advance(65.0)

        # Record 10 /api/state calls: 4 full 200 (10000B) + 6 304 (0B)
        # Latencies: [10, 20, 30, 40, 50, 1, 2, 3, 4, 5] -> plus 100 from /api/submit
        for idx, ms in enumerate((10.0, 20.0, 30.0, 40.0)):
            mon.record_http("GET", f"/api/state?v={idx}", 200, ms, 10000, not_modified=False)
        for ms in (1.0, 2.0, 3.0, 4.0, 5.0):
            mon.record_http("GET", "/api/state", 304, ms, 0, not_modified=True)
        # Also verify status=304 auto-marks not_modified even if flag omitted
        mon.record_http("GET", "/api/state", 304, 6.0, 0)

        # Record 1 extra route
        mon.record_http("GET", "/api/perf?sample=1", 200, 50.0, 2048)

        http_apm = mon.snapshot(sample_hw=False)["http_apm"]
        self.assertEqual(http_apm["total_requests"], 12)
        self.assertEqual(http_apm["requests_60s"], 11)
        self.assertAlmostEqual(http_apm["qps_60s"], round(11 / 60.0, 3), places=3)

        # Sorted latencies (12 items): [1, 2, 3, 4, 5, 6, 10, 20, 30, 40, 50, 100]
        # p50: k = 11 * 0.5 = 5.5 -> (6 + 10) / 2 = 8.0
        # p95: k = 11 * 0.95 = 10.45 -> 50 + 50 * 0.45 = 72.5
        self.assertEqual(http_apm["p50_ms"], 8.0)
        self.assertEqual(http_apm["p95_ms"], 72.5)
        self.assertEqual(http_apm["max_ms"], 100.0)

        # /api/state special stats: 4x 10000B + 6x 0B -> avg_bytes=4000.0, saved=60.0%
        st = http_apm["api_state"]
        self.assertEqual(st["calls"], 10)
        self.assertEqual(st["not_modified_304"], 6)
        self.assertEqual(st["avg_bytes"], 4000.0)
        self.assertEqual(st["last_bytes"], 0)
        self.assertEqual(st["saved_ratio_pct"], 60.0)

        # Route aggregation sorted by count desc; query strings normalized
        routes = {r["path"]: r for r in http_apm["routes"]}
        self.assertEqual(http_apm["routes"][0]["path"], "/api/state")
        self.assertEqual(routes["/api/state"]["count"], 10)
        self.assertEqual(routes["/api/state"]["avg_bytes"], 4000.0)
        self.assertEqual(routes["/api/perf"]["count"], 1)
        self.assertEqual(routes["/api/perf"]["p50_ms"], 50.0)
        self.assertEqual(routes["/api/perf"]["avg_bytes"], 2048.0)

    def test_state_304_edge_cases(self) -> None:
        mon = PerfMonitor()
        # Empty state
        st0 = mon.snapshot(sample_hw=False)["http_apm"]["api_state"]
        self.assertEqual(st0["calls"], 0)
        self.assertEqual(st0["saved_ratio_pct"], 0.0)
        self.assertIsNone(st0["last_bytes"])

        # All 304 calls -> 100% saved
        mon.record_http("GET", "/api/state", 304, 1.5, 0, not_modified=True)
        st1 = mon.snapshot(sample_hw=False)["http_apm"]["api_state"]
        self.assertEqual(st1["saved_ratio_pct"], 100.0)

        # All 200 calls -> 0% saved
        mon2 = PerfMonitor()
        mon2.record_http("GET", "/api/state", 200, 12.0, 8000)
        mon2.record_http("GET", "/api/state", 200, 14.0, 12000)
        st2 = mon2.snapshot(sample_hw=False)["http_apm"]["api_state"]
        self.assertEqual(st2["saved_ratio_pct"], 0.0)
        self.assertEqual(st2["avg_bytes"], 10000.0)
        self.assertEqual(st2["last_bytes"], 12000)


class TestTaskStageApm(unittest.TestCase):
    def test_stage_ratios_and_honest_ttft_note(self) -> None:
        mon = PerfMonitor()
        mon.record_task_stage(
            task_id=101,
            worker="local",
            model="neutrino-2",
            status="passed",
            cache_hit=False,
            queue_wait_ms=100.0,
            classify_ms=50.0,
            preflight_ms=50.0,
            db_ms=50.0,
            gen_ms=750.0,
            total_ms=1000.0,
            tokens=150,
            ttft_ms=None,
        )
        mon.record_task_stage(
            task_id=102,
            worker="local",
            model="neutrino-2",
            status="passed",
            cache_hit=True,
            queue_wait_ms=100.0,
            classify_ms=50.0,
            preflight_ms=50.0,
            db_ms=50.0,
            gen_ms=750.0,
            total_ms=None,  # should auto-sum known stages -> 1000.0
            tokens=300,
            ttft_ms=None,
        )

        apm = mon.snapshot(sample_hw=False)["task_apm"]
        self.assertEqual(apm["total_tasks"], 2)
        self.assertEqual(apm["cache_hits"], 1)
        self.assertEqual(apm["cache_hit_ratio_pct"], 50.0)
        self.assertEqual(apm["avg_total_ms"], 1000.0)
        # Task 101: 150 / 0.75 = 200 tok/s; Task 102: 300 / 0.75 = 400 tok/s -> avg 300 tok/s
        self.assertEqual(apm["avg_tok_per_s"], 300.0)

        # TTFT must never be fabricated
        self.assertIsNone(apm["ttft_avg_ms"])
        self.assertEqual(apm["ttft_note"], TTFT_NON_STREAM_NOTE)
        for rec in apm["recent"]:
            self.assertIsNone(rec["ttft_ms"])
            self.assertEqual(rec["ttft_note"], TTFT_NON_STREAM_NOTE)

        stages = apm["stages"]
        self.assertEqual(stages["queue_wait_ms"]["avg_ms"], 100.0)
        self.assertEqual(stages["queue_wait_ms"]["ratio_pct"], 10.0)
        self.assertEqual(stages["classify_ms"]["ratio_pct"], 5.0)
        self.assertEqual(stages["preflight_ms"]["ratio_pct"], 5.0)
        self.assertEqual(stages["db_ms"]["ratio_pct"], 5.0)
        self.assertEqual(stages["gen_ms"]["avg_ms"], 750.0)
        self.assertEqual(stages["gen_ms"]["ratio_pct"], 75.0)
        self.assertAlmostEqual(sum(s["ratio_pct"] for s in stages.values()), 100.0, places=1)

    def test_partial_none_stages_and_measured_ttft(self) -> None:
        mon = PerfMonitor()
        mon.record_task_stage(
            task_id=201,
            worker="remote-a",
            model="deepseek-chat",
            status="passed",
            gen_ms=400.0,
            db_ms=100.0,
            tokens=80,
            ttft_ms=85.5,
        )
        apm = mon.snapshot(sample_hw=False)["task_apm"]
        self.assertEqual(apm["ttft_avg_ms"], 85.5)
        self.assertIsNone(apm["ttft_note"])
        self.assertIsNone(apm["stages"]["queue_wait_ms"]["avg_ms"])
        self.assertEqual(apm["stages"]["queue_wait_ms"]["ratio_pct"], 0.0)
        self.assertEqual(apm["stages"]["gen_ms"]["ratio_pct"], 80.0)
        self.assertEqual(apm["stages"]["db_ms"]["ratio_pct"], 20.0)
        self.assertEqual(apm["recent"][0]["total_ms"], 500.0)
        self.assertEqual(apm["recent"][0]["tok_per_s"], 200.0)


class TestThreadSafetyAndModuleApi(unittest.TestCase):
    def test_concurrent_recording_and_module_convenience_api(self) -> None:
        mon = perf_monitor.reset_monitor(
            hw_ttl=1.5,
            gpu_ttl=2.0,
            cpu_reader=lambda: ("win32_ctypes", (100, 200, 100)),
            ram_reader=lambda: ("win32_ctypes", {"ram_used_mb": 4096.0, "ram_total_mb": 16384.0, "ram_available_mb": 12288.0, "ram_pct": 25.0}),
            gpu_reader=lambda: perf_monitor._unavailable_gpu("mock"),
        )
        errors: list[Exception] = []

        def worker(tid: int) -> None:
            try:
                for i in range(25):
                    perf_monitor.record_http("GET", "/api/state", 200, 5.0 + i, 1024)
                    perf_monitor.record_task_stage(
                        task_id=f"{tid}-{i}",
                        worker=f"w{tid}",
                        model="m",
                        status="passed",
                        gen_ms=50.0,
                        tokens=10,
                    )
                    if i % 10 == 0:
                        perf_monitor.snapshot(sample_hw=True)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        snap = perf_monitor.snapshot(sample_hw=False)
        self.assertIs(perf_monitor.get_monitor(), mon)
        self.assertEqual(snap["http_apm"]["total_requests"], 100)
        self.assertEqual(snap["task_apm"]["total_tasks"], 100)


if __name__ == "__main__":
    unittest.main()
