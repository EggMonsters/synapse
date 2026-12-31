"""Lightweight on-demand Performance Monitor & APM Profiler for Synapse.

Design invariants:
- Pure Python 3.12 standard library only (zero third-party dependencies).
- Zero background threads / zero idle overhead: hardware metrics are sampled
  lazily on demand with TTL caching (default 1.5s for CPU/RAM, >= 2.0s for GPU).
- Thread-safe HTTP & task-stage APM ring buffers that never block on hardware
  subprocess calls.
- Honest telemetry: unavailable or unmeasured metrics are returned as None
  with explicit notes (e.g., TTFT for non-streaming calls), never fabricated.
"""

from __future__ import annotations

import ctypes
import math
import os
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

DEFAULT_HW_TTL = 1.5
DEFAULT_GPU_TTL = 2.5
MIN_GPU_TTL = 2.0
DEFAULT_HISTORY_MAXLEN = 120
DEFAULT_HTTP_MAXLEN = 200
DEFAULT_TASK_MAXLEN = 100
DEFAULT_RECENT_TASKS_LIMIT = 30
DEFAULT_NVIDIA_SMI_TIMEOUT = 2.0

TTFT_NON_STREAM_NOTE = "非流式(stream=False)未采集"
STAGE_KEYS = (
    "queue_wait_ms",
    "classify_ms",
    "preflight_ms",
    "db_ms",
    "gen_ms",
)
_NA_TOKENS = frozenset({
    "",
    "n/a",
    "[n/a]",
    "not supported",
    "[not supported]",
    "null",
    "none",
    "-",
})


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds")


def _filetime_to_int(ft: _FILETIME) -> int:
    return ((int(ft.dwHighDateTime) & 0xFFFFFFFF) << 32) | (int(ft.dwLowDateTime) & 0xFFFFFFFF)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _optional_float(value: Any, *, allow_negative: bool = False) -> float | None:
    if value is None:
        return None
    if isinstance(value, str):
        token = value.strip()
        if token.lower() in _NA_TOKENS:
            return None
        try:
            num = float(token)
        except ValueError:
            return None
    else:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
    if not math.isfinite(num):
        return None
    if not allow_negative and num < 0.0:
        return 0.0
    return num


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    low = math.floor(k)
    high = math.ceil(k)
    if low == high:
        return round(sorted_vals[int(k)], 2)
    interpolated = sorted_vals[low] + (sorted_vals[high] - sorted_vals[low]) * (k - low)
    return round(interpolated, 2)


def normalize_http_path(path: str) -> str:
    raw = str(path or "/").strip()
    if not raw:
        return "/"
    base = raw.split("?", 1)[0].split("#", 1)[0].strip()
    if not base:
        return "/"
    if len(base) > 1 and base.endswith("/"):
        base = base.rstrip("/")
    return base


def compute_cpu_pct_win32(
    prev_times: tuple[int, int, int],
    curr_times: tuple[int, int, int],
) -> float | None:
    """Compute Windows CPU utilization % from two GetSystemTimes (idle, kernel, user) samples.

    Note: In Win32 GetSystemTimes, kernel time already includes idle time, so:
        utilization = (1 - delta_idle / (delta_kernel + delta_user)) * 100
    """
    prev_idle, prev_kernel, prev_user = prev_times
    curr_idle, curr_kernel, curr_user = curr_times
    delta_idle = curr_idle - prev_idle
    delta_kernel = curr_kernel - prev_kernel
    delta_user = curr_user - prev_user
    delta_total = delta_kernel + delta_user
    if delta_total <= 0:
        return None
    ratio = 1.0 - (delta_idle / delta_total)
    return round(_clamp(ratio * 100.0, 0.0, 100.0), 1)


def compute_cpu_pct_proc_stat(
    prev_times: tuple[int, int],
    curr_times: tuple[int, int],
) -> float | None:
    """Compute Linux CPU utilization % from two /proc/stat (idle, total) samples."""
    prev_idle, prev_total = prev_times
    curr_idle, curr_total = curr_times
    delta_idle = curr_idle - prev_idle
    delta_total = curr_total - prev_total
    if delta_total <= 0:
        return None
    ratio = 1.0 - (delta_idle / delta_total)
    return round(_clamp(ratio * 100.0, 0.0, 100.0), 1)


def parse_proc_stat(text: str) -> tuple[int, int] | None:
    """Parse aggregate CPU (idle_all, total) ticks from /proc/stat text."""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("cpu "):
            continue
        parts = line.split()
        if len(parts) < 5:
            return None
        try:
            values = [int(p) for p in parts[1:]]
        except ValueError:
            return None
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        return (idle, total)
    return None


def parse_proc_meminfo(text: str) -> dict[str, float | None] | None:
    """Parse RAM metrics in MB from /proc/meminfo text."""
    fields_kb: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens:
            continue
        try:
            fields_kb[key.strip()] = int(tokens[0])
        except ValueError:
            continue
    total_kb = fields_kb.get("MemTotal")
    if total_kb is None or total_kb <= 0:
        return None
    if "MemAvailable" in fields_kb:
        avail_kb = fields_kb["MemAvailable"]
    else:
        avail_kb = (
            fields_kb.get("MemFree", 0)
            + fields_kb.get("Buffers", 0)
            + fields_kb.get("Cached", 0)
        )
    total_mb = round(total_kb / 1024.0, 1)
    avail_mb = round(max(0.0, avail_kb / 1024.0), 1)
    used_mb = round(max(0.0, total_mb - avail_mb), 1)
    ram_pct = round(_clamp((used_mb / total_mb) * 100.0, 0.0, 100.0), 1) if total_mb > 0 else None
    return {
        "ram_used_mb": used_mb,
        "ram_total_mb": total_mb,
        "ram_available_mb": avail_mb,
        "ram_pct": ram_pct,
    }


def _unavailable_gpu(error: str | None = None) -> dict[str, Any]:
    return {
        "available": False,
        "gpu_name": None,
        "gpu_util_pct": None,
        "vram_used_mb": None,
        "vram_total_mb": None,
        "vram_pct": None,
        "power_w": None,
        "temp_c": None,
        "source": "unavailable",
        "error": error,
    }


def parse_nvidia_smi_output(text: str) -> dict[str, Any]:
    """Parse CSV output from nvidia-smi --query-gpu=... --format=csv,noheader,nounits."""
    if not text or not text.strip():
        return _unavailable_gpu("empty nvidia-smi output")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.rsplit(",", 5)]
        if len(parts) != 6:
            continue
        gpu_name = parts[0] or None
        gpu_util_pct = _optional_float(parts[1])
        vram_used_mb = _optional_float(parts[2])
        vram_total_mb = _optional_float(parts[3])
        power_w = _optional_float(parts[4])
        temp_c = _optional_float(parts[5], allow_negative=True)
        if gpu_name is None and vram_total_mb is None and gpu_util_pct is None:
            continue
        if gpu_util_pct is not None:
            gpu_util_pct = round(_clamp(gpu_util_pct, 0.0, 100.0), 1)
        if vram_used_mb is not None:
            vram_used_mb = round(vram_used_mb, 1)
        if vram_total_mb is not None:
            vram_total_mb = round(vram_total_mb, 1)
        if power_w is not None:
            power_w = round(power_w, 2)
        if temp_c is not None:
            temp_c = round(temp_c, 1)
        vram_pct: float | None = None
        if vram_used_mb is not None and vram_total_mb is not None and vram_total_mb > 0:
            vram_pct = round(_clamp((vram_used_mb / vram_total_mb) * 100.0, 0.0, 100.0), 1)
        return {
            "available": True,
            "gpu_name": gpu_name,
            "gpu_util_pct": gpu_util_pct,
            "vram_used_mb": vram_used_mb,
            "vram_total_mb": vram_total_mb,
            "vram_pct": vram_pct,
            "power_w": power_w,
            "temp_c": temp_c,
            "source": "nvidia_smi",
            "error": None,
        }
    return _unavailable_gpu("unparseable nvidia-smi output")


def _read_win32_cpu_times() -> tuple[int, int, int] | None:
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_system_times = kernel32.GetSystemTimes
        get_system_times.argtypes = [
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        get_system_times.restype = ctypes.c_int
        idle_ft = _FILETIME()
        kernel_ft = _FILETIME()
        user_ft = _FILETIME()
        ok = get_system_times(
            ctypes.byref(idle_ft),
            ctypes.byref(kernel_ft),
            ctypes.byref(user_ft),
        )
        if not ok:
            return None
        return (
            _filetime_to_int(idle_ft),
            _filetime_to_int(kernel_ft),
            _filetime_to_int(user_ft),
        )
    except Exception:
        return None


def _read_win32_ram() -> dict[str, float | None] | None:
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        global_mem = kernel32.GlobalMemoryStatusEx
        global_mem.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
        global_mem.restype = ctypes.c_int
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        ok = global_mem(ctypes.byref(stat))
        if not ok or stat.ullTotalPhys <= 0:
            return None
        total_mb = round(stat.ullTotalPhys / (1024.0 * 1024.0), 1)
        avail_mb = round(stat.ullAvailPhys / (1024.0 * 1024.0), 1)
        used_mb = round(max(0.0, total_mb - avail_mb), 1)
        ram_pct = round(_clamp((used_mb / total_mb) * 100.0, 0.0, 100.0), 1) if total_mb > 0 else None
        return {
            "ram_used_mb": used_mb,
            "ram_total_mb": total_mb,
            "ram_available_mb": avail_mb,
            "ram_pct": ram_pct,
        }
    except Exception:
        return None


def _default_cpu_reader() -> tuple[str, tuple[int, ...] | None]:
    if sys.platform == "win32":
        times = _read_win32_cpu_times()
        if times is not None:
            return ("win32_ctypes", times)
        return ("unavailable", None)
    try:
        with open("/proc/stat", "r", encoding="utf-8", errors="replace") as fh:
            parsed = parse_proc_stat(fh.read())
        if parsed is not None:
            return ("proc_stat", parsed)
    except OSError:
        pass
    return ("unavailable", None)


def _default_ram_reader() -> tuple[str, dict[str, float | None]]:
    empty = {
        "ram_used_mb": None,
        "ram_total_mb": None,
        "ram_available_mb": None,
        "ram_pct": None,
    }
    if sys.platform == "win32":
        data = _read_win32_ram()
        if data is not None:
            return ("win32_ctypes", data)
        return ("unavailable", empty)
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
            parsed = parse_proc_meminfo(fh.read())
        if parsed is not None:
            return ("proc_meminfo", parsed)
    except OSError:
        pass
    return ("unavailable", empty)


def _default_gpu_reader(timeout: float = DEFAULT_NVIDIA_SMI_TIMEOUT) -> dict[str, Any]:
    cmd = [
        "nvidia-smi",
        "--query-gpu=name,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu",
        "--format=csv,noheader,nounits",
    ]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(cmd, **kwargs)
    except FileNotFoundError:
        return _unavailable_gpu("nvidia-smi not found")
    except subprocess.TimeoutExpired:
        return _unavailable_gpu("nvidia-smi timed out")
    except OSError as exc:
        return _unavailable_gpu(f"nvidia-smi os error: {exc.__class__.__name__}")
    except Exception as exc:
        return _unavailable_gpu(f"nvidia-smi error: {exc.__class__.__name__}")
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        detail = err[0][:120] if err else f"exit code {proc.returncode}"
        return _unavailable_gpu(detail)
    return parse_nvidia_smi_output(proc.stdout or "")


class PerfMonitor:
    """Thread-safe, lazy-sampled hardware monitor and HTTP/task APM profiler."""

    def __init__(
        self,
        *,
        hw_ttl: float = DEFAULT_HW_TTL,
        gpu_ttl: float = DEFAULT_GPU_TTL,
        history_maxlen: int = DEFAULT_HISTORY_MAXLEN,
        http_maxlen: int = DEFAULT_HTTP_MAXLEN,
        task_maxlen: int = DEFAULT_TASK_MAXLEN,
        recent_tasks_limit: int = DEFAULT_RECENT_TASKS_LIMIT,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
        cpu_reader: Callable[[], tuple[str, tuple[int, ...] | None]] | None = None,
        ram_reader: Callable[[], tuple[str, dict[str, float | None]]] | None = None,
        gpu_reader: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._hw_ttl = max(0.0, float(hw_ttl))
        self._gpu_ttl = max(MIN_GPU_TTL, float(gpu_ttl))
        self._history_maxlen = max(1, int(history_maxlen))
        self._http_maxlen = max(1, int(http_maxlen))
        self._task_maxlen = max(1, int(task_maxlen))
        self._recent_tasks_limit = max(1, int(recent_tasks_limit))

        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time
        self._cpu_reader = cpu_reader or _default_cpu_reader
        self._ram_reader = ram_reader or _default_ram_reader
        self._gpu_reader = gpu_reader or _default_gpu_reader

        self._data_lock = threading.Lock()
        self._hw_lock = threading.Lock()

        # Hardware lazy sampling state
        self._prev_cpu_source: str | None = None
        self._prev_cpu_times: tuple[int, ...] | None = None
        self._last_cpu_pct: float | None = None
        self._last_hw_mono: float | None = None
        self._last_gpu_mono: float | None = None
        self._hw_cache: dict[str, Any] | None = None
        self._gpu_cache: dict[str, Any] | None = None
        self._history: deque[dict[str, Any]] = deque(maxlen=self._history_maxlen)

        # HTTP APM state
        self._http_records: deque[dict[str, Any]] = deque(maxlen=self._http_maxlen)
        self._http_ts_60s: deque[float] = deque(maxlen=10000)
        self._http_total_requests: int = 0

        # Task stage APM state
        self._task_records: deque[dict[str, Any]] = deque(maxlen=self._task_maxlen)
        self._task_total_records: int = 0

    @staticmethod
    def _copy_hardware(hw: dict[str, Any]) -> dict[str, Any]:
        copied = dict(hw)
        if isinstance(copied.get("gpu"), dict):
            copied["gpu"] = dict(copied["gpu"])
        return copied

    def _empty_hardware(self, now_wall: float) -> dict[str, Any]:
        return {
            "ts": round(now_wall, 3),
            "iso_ts": _utc_iso(now_wall),
            "sampled": False,
            "source": "unavailable",
            "cpu_pct": None,
            "cpu_cores": os.cpu_count(),
            "cpu_source": "unavailable",
            "ram_used_mb": None,
            "ram_total_mb": None,
            "ram_available_mb": None,
            "ram_pct": None,
            "ram_source": "unavailable",
            "gpu": _unavailable_gpu("not sampled yet"),
            "hw_ttl_sec": self._hw_ttl,
            "gpu_ttl_sec": self._gpu_ttl,
        }

    def sample_hardware(self, force: bool = False) -> dict[str, Any]:
        """Sample CPU, RAM, and GPU metrics lazily with TTL caching (no background threads)."""
        now_mono = float(self._clock())
        if not force:
            with self._data_lock:
                if (
                    self._hw_cache is not None
                    and self._last_hw_mono is not None
                    and (now_mono - self._last_hw_mono) < self._hw_ttl
                ):
                    return self._copy_hardware(self._hw_cache)

        with self._hw_lock:
            now_mono = float(self._clock())
            if not force:
                with self._data_lock:
                    if (
                        self._hw_cache is not None
                        and self._last_hw_mono is not None
                        and (now_mono - self._last_hw_mono) < self._hw_ttl
                    ):
                        return self._copy_hardware(self._hw_cache)

            cpu_source, cpu_times = self._safe_read_cpu()
            ram_source, ram_data = self._safe_read_ram()

            need_gpu = (
                force
                or self._gpu_cache is None
                or self._last_gpu_mono is None
                or (now_mono - self._last_gpu_mono) >= self._gpu_ttl
            )
            if need_gpu:
                gpu_data = self._safe_read_gpu()
                gpu_mono = float(self._clock())
            else:
                gpu_data = dict(self._gpu_cache) if self._gpu_cache is not None else _unavailable_gpu()
                gpu_mono = self._last_gpu_mono

            cpu_pct = self._compute_next_cpu_pct(cpu_source, cpu_times)
            now_wall = float(self._wall_clock())
            iso_ts = _utc_iso(now_wall)
            sample_mono = float(self._clock())

            hw_snapshot: dict[str, Any] = {
                "ts": round(now_wall, 3),
                "iso_ts": iso_ts,
                "sampled": True,
                "source": cpu_source,
                "cpu_pct": cpu_pct,
                "cpu_cores": os.cpu_count(),
                "cpu_source": cpu_source,
                "ram_used_mb": ram_data.get("ram_used_mb"),
                "ram_total_mb": ram_data.get("ram_total_mb"),
                "ram_available_mb": ram_data.get("ram_available_mb"),
                "ram_pct": ram_data.get("ram_pct"),
                "ram_source": ram_source,
                "gpu": dict(gpu_data),
                "hw_ttl_sec": self._hw_ttl,
                "gpu_ttl_sec": self._gpu_ttl,
            }

            history_point: dict[str, Any] = {
                "ts": round(now_wall, 3),
                "iso_ts": iso_ts,
                "cpu_pct": cpu_pct,
                "ram_pct": ram_data.get("ram_pct"),
                "ram_used_mb": ram_data.get("ram_used_mb"),
                "gpu_util_pct": gpu_data.get("gpu_util_pct"),
                "vram_pct": gpu_data.get("vram_pct"),
                "vram_used_mb": gpu_data.get("vram_used_mb"),
                "power_w": gpu_data.get("power_w"),
                "temp_c": gpu_data.get("temp_c"),
            }

            with self._data_lock:
                self._hw_cache = hw_snapshot
                self._last_hw_mono = sample_mono
                self._gpu_cache = dict(gpu_data)
                self._last_gpu_mono = gpu_mono
                self._history.append(history_point)
                return self._copy_hardware(hw_snapshot)

    def _safe_read_cpu(self) -> tuple[str, tuple[int, ...] | None]:
        try:
            source, times = self._cpu_reader()
            if source not in ("win32_ctypes", "proc_stat"):
                return ("unavailable", None)
            if times is None:
                return ("unavailable", None)
            return (source, tuple(int(x) for x in times))
        except Exception:
            return ("unavailable", None)

    def _safe_read_ram(self) -> tuple[str, dict[str, float | None]]:
        empty = {
            "ram_used_mb": None,
            "ram_total_mb": None,
            "ram_available_mb": None,
            "ram_pct": None,
        }
        try:
            source, data = self._ram_reader()
            if not isinstance(data, dict):
                return ("unavailable", empty)
            return (
                str(source or "unavailable"),
                {
                    "ram_used_mb": _optional_float(data.get("ram_used_mb")),
                    "ram_total_mb": _optional_float(data.get("ram_total_mb")),
                    "ram_available_mb": _optional_float(data.get("ram_available_mb")),
                    "ram_pct": _optional_float(data.get("ram_pct")),
                },
            )
        except Exception:
            return ("unavailable", empty)

    def _safe_read_gpu(self) -> dict[str, Any]:
        try:
            data = self._gpu_reader()
            if isinstance(data, dict) and "available" in data:
                return dict(data)
            return _unavailable_gpu("invalid gpu reader response")
        except Exception as exc:
            return _unavailable_gpu(f"gpu reader error: {exc.__class__.__name__}")

    def _compute_next_cpu_pct(
        self,
        source: str,
        times: tuple[int, ...] | None,
    ) -> float | None:
        if source == "unavailable" or times is None:
            self._prev_cpu_source = None
            self._prev_cpu_times = None
            self._last_cpu_pct = None
            return None
        if self._prev_cpu_source != source or self._prev_cpu_times is None:
            self._prev_cpu_source = source
            self._prev_cpu_times = times
            return self._last_cpu_pct
        pct: float | None = None
        if source == "win32_ctypes" and len(times) == 3 and len(self._prev_cpu_times) == 3:
            pct = compute_cpu_pct_win32(
                (self._prev_cpu_times[0], self._prev_cpu_times[1], self._prev_cpu_times[2]),
                (times[0], times[1], times[2]),
            )
        elif source == "proc_stat" and len(times) == 2 and len(self._prev_cpu_times) == 2:
            pct = compute_cpu_pct_proc_stat(
                (self._prev_cpu_times[0], self._prev_cpu_times[1]),
                (times[0], times[1]),
            )
        self._prev_cpu_times = times
        if pct is not None:
            self._last_cpu_pct = pct
        return self._last_cpu_pct

    def record_http(
        self,
        method: str,
        path: str,
        status: int,
        ms: float,
        response_bytes: int,
        not_modified: bool = False,
    ) -> dict[str, Any]:
        """Record one HTTP request into the thread-safe APM ring buffer."""
        now_mono = float(self._clock())
        now_wall = float(self._wall_clock())
        norm_method = str(method or "GET").strip().upper() or "GET"
        norm_path = normalize_http_path(path)
        norm_status = int(status)
        norm_ms = round(max(0.0, float(ms)), 2)
        norm_bytes = max(0, int(response_bytes))
        is_not_modified = bool(not_modified) or (norm_status == 304)

        entry: dict[str, Any] = {
            "ts": round(now_wall, 3),
            "mono": now_mono,
            "method": norm_method,
            "path": norm_path,
            "status": norm_status,
            "ms": norm_ms,
            "response_bytes": norm_bytes,
            "not_modified": is_not_modified,
        }
        with self._data_lock:
            self._http_total_requests += 1
            self._http_records.append(entry)
            self._http_ts_60s.append(now_mono)
            cutoff = now_mono - 60.0
            while self._http_ts_60s and self._http_ts_60s[0] < cutoff:
                self._http_ts_60s.popleft()
        return {k: v for k, v in entry.items() if k != "mono"}

    def record_task_stage(
        self,
        task_id: Any,
        worker: str,
        model: str,
        status: str,
        cache_hit: bool = False,
        queue_wait_ms: float | None = None,
        classify_ms: float | None = None,
        preflight_ms: float | None = None,
        db_ms: float | None = None,
        gen_ms: float | None = None,
        total_ms: float | None = None,
        tokens: int = 0,
        ttft_ms: float | None = None,
    ) -> dict[str, Any]:
        """Record per-stage timing breakdown for one executed task (thread-safe)."""
        now_wall = float(self._wall_clock())
        stages: dict[str, float | None] = {
            "queue_wait_ms": _optional_float(queue_wait_ms),
            "classify_ms": _optional_float(classify_ms),
            "preflight_ms": _optional_float(preflight_ms),
            "db_ms": _optional_float(db_ms),
            "gen_ms": _optional_float(gen_ms),
        }
        for key, val in stages.items():
            if val is not None:
                stages[key] = round(val, 2)

        norm_total = _optional_float(total_ms)
        if norm_total is not None:
            norm_total = round(norm_total, 2)
        else:
            known = [v for v in stages.values() if v is not None]
            norm_total = round(sum(known), 2) if known else None

        norm_tokens = max(0, int(tokens or 0))
        tok_per_s: float | None = None
        if norm_tokens > 0 and stages["gen_ms"] is not None and stages["gen_ms"] > 0:
            tok_per_s = round(norm_tokens / (stages["gen_ms"] / 1000.0), 2)

        norm_ttft = _optional_float(ttft_ms)
        if norm_ttft is not None:
            norm_ttft = round(norm_ttft, 2)
            ttft_note: str | None = None
        else:
            ttft_note = TTFT_NON_STREAM_NOTE

        entry: dict[str, Any] = {
            "ts": round(now_wall, 3),
            "iso_ts": _utc_iso(now_wall),
            "task_id": task_id,
            "worker": str(worker or ""),
            "model": str(model or ""),
            "status": str(status or ""),
            "cache_hit": bool(cache_hit),
            "queue_wait_ms": stages["queue_wait_ms"],
            "classify_ms": stages["classify_ms"],
            "preflight_ms": stages["preflight_ms"],
            "db_ms": stages["db_ms"],
            "gen_ms": stages["gen_ms"],
            "total_ms": norm_total,
            "tokens": norm_tokens,
            "tok_per_s": tok_per_s,
            "ttft_ms": norm_ttft,
            "ttft_note": ttft_note,
        }
        with self._data_lock:
            self._task_total_records += 1
            self._task_records.append(entry)
        return dict(entry)

    def _build_http_apm(self, now_mono: float) -> dict[str, Any]:
        with self._data_lock:
            cutoff = now_mono - 60.0
            while self._http_ts_60s and self._http_ts_60s[0] < cutoff:
                self._http_ts_60s.popleft()
            requests_60s = len(self._http_ts_60s)
            total_requests = self._http_total_requests
            records = list(self._http_records)

        latencies = sorted(r["ms"] for r in records)
        avg_ms = round(sum(latencies) / len(latencies), 2) if latencies else None
        p50_ms = _percentile(latencies, 50.0)
        p95_ms = _percentile(latencies, 95.0)
        max_ms = round(latencies[-1], 2) if latencies else None

        by_route_records: dict[str, list[dict[str, Any]]] = {}
        for rec in records:
            by_route_records.setdefault(rec["path"], []).append(rec)

        routes: list[dict[str, Any]] = []
        for path, items in by_route_records.items():
            r_lat = sorted(i["ms"] for i in items)
            r_bytes = sum(i["response_bytes"] for i in items)
            routes.append({
                "path": path,
                "count": len(items),
                "p50_ms": _percentile(r_lat, 50.0),
                "p95_ms": _percentile(r_lat, 95.0),
                "max_ms": round(r_lat[-1], 2),
                "avg_bytes": round(r_bytes / len(items), 1),
            })
        routes.sort(key=lambda r: (-r["count"], r["path"]))

        state_items = by_route_records.get("/api/state", [])
        state_calls = len(state_items)
        state_304 = sum(1 for i in state_items if i["not_modified"])
        if state_calls > 0:
            total_state_bytes = sum(i["response_bytes"] for i in state_items)
            state_avg_bytes = round(total_state_bytes / state_calls, 1)
            state_last_bytes: int | None = state_items[-1]["response_bytes"]
            full_items = [i["response_bytes"] for i in state_items if not i["not_modified"]]
            if full_items:
                avg_full_bytes = sum(full_items) / len(full_items)
                expected_bytes = avg_full_bytes * state_calls
                if expected_bytes > 0:
                    saved_ratio_pct = round(
                        _clamp(((expected_bytes - total_state_bytes) / expected_bytes) * 100.0, 0.0, 100.0),
                        1,
                    )
                else:
                    saved_ratio_pct = round((state_304 / state_calls) * 100.0, 1)
            else:
                saved_ratio_pct = round((state_304 / state_calls) * 100.0, 1)
        else:
            state_avg_bytes = 0.0
            state_last_bytes = None
            saved_ratio_pct = 0.0

        return {
            "total_requests": total_requests,
            "window_requests": len(records),
            "requests_60s": requests_60s,
            "qps_60s": round(requests_60s / 60.0, 3),
            "avg_ms": avg_ms,
            "p50_ms": p50_ms,
            "p95_ms": p95_ms,
            "max_ms": max_ms,
            "routes": routes,
            "api_state": {
                "calls": state_calls,
                "not_modified_304": state_304,
                "avg_bytes": state_avg_bytes,
                "last_bytes": state_last_bytes,
                "saved_ratio_pct": saved_ratio_pct,
            },
        }

    def _build_task_apm(self) -> dict[str, Any]:
        with self._data_lock:
            total_tasks = self._task_total_records
            records = list(self._task_records)

        window_tasks = len(records)
        cache_hits = sum(1 for r in records if r["cache_hit"])
        cache_hit_ratio_pct = round((cache_hits / window_tasks) * 100.0, 1) if window_tasks > 0 else 0.0

        totals = [r["total_ms"] for r in records if r["total_ms"] is not None]
        avg_total_ms = round(sum(totals) / len(totals), 2) if totals else None

        tps_vals = [r["tok_per_s"] for r in records if r["tok_per_s"] is not None]
        avg_tok_per_s = round(sum(tps_vals) / len(tps_vals), 2) if tps_vals else None

        ttft_vals = [r["ttft_ms"] for r in records if r["ttft_ms"] is not None]
        if ttft_vals:
            ttft_avg_ms: float | None = round(sum(ttft_vals) / len(ttft_vals), 2)
            ttft_note: str | None = (
                None if len(ttft_vals) == window_tasks else f"部分任务{TTFT_NON_STREAM_NOTE}"
            )
        else:
            ttft_avg_ms = None
            ttft_note = TTFT_NON_STREAM_NOTE

        stage_sums: dict[str, float] = {}
        stage_counts: dict[str, int] = {}
        for key in STAGE_KEYS:
            vals = [r[key] for r in records if r[key] is not None]
            stage_sums[key] = sum(vals)
            stage_counts[key] = len(vals)

        grand_stage_sum = sum(stage_sums.values())
        stages_summary: dict[str, dict[str, Any]] = {}
        for key in STAGE_KEYS:
            cnt = stage_counts[key]
            avg_val = round(stage_sums[key] / cnt, 2) if cnt > 0 else None
            ratio_pct = (
                round(_clamp((stage_sums[key] / grand_stage_sum) * 100.0, 0.0, 100.0), 1)
                if grand_stage_sum > 0
                else 0.0
            )
            stages_summary[key] = {
                "avg_ms": avg_val,
                "ratio_pct": ratio_pct,
                "samples": cnt,
            }

        recent = [dict(r) for r in reversed(records[-self._recent_tasks_limit:])]

        return {
            "total_tasks": total_tasks,
            "window_tasks": window_tasks,
            "cache_hits": cache_hits,
            "cache_hit_ratio_pct": cache_hit_ratio_pct,
            "avg_total_ms": avg_total_ms,
            "avg_tok_per_s": avg_tok_per_s,
            "ttft_avg_ms": ttft_avg_ms,
            "ttft_note": ttft_note,
            "stages": stages_summary,
            "recent": recent,
        }

    def snapshot(
        self,
        sample_hw: bool = True,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return a JSON-serializable aggregated performance & APM snapshot."""
        now_wall = float(self._wall_clock())
        if sample_hw:
            hw = self.sample_hardware(force=False)
        else:
            with self._data_lock:
                hw = (
                    self._copy_hardware(self._hw_cache)
                    if self._hw_cache is not None
                    else self._empty_hardware(now_wall)
                )

        now_mono = float(self._clock())
        with self._data_lock:
            history = [dict(pt) for pt in self._history]

        http_apm = self._build_http_apm(now_mono)
        task_apm = self._build_task_apm()
        extra_payload: Any = dict(extra) if isinstance(extra, dict) else ({} if extra is None else extra)

        return {
            "ts": round(now_wall, 3),
            "iso_ts": _utc_iso(now_wall),
            "hardware": hw,
            "history": history,
            "http_apm": http_apm,
            "task_apm": task_apm,
            "extra": extra_payload,
        }


# ---------------------------------------------------------------------------
# Module-level singleton & convenience functions
# ---------------------------------------------------------------------------

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_MONITOR: PerfMonitor | None = None


def get_monitor() -> PerfMonitor:
    """Return the process-wide default PerfMonitor singleton (lazily created)."""
    global _DEFAULT_MONITOR
    if _DEFAULT_MONITOR is None:
        with _DEFAULT_LOCK:
            if _DEFAULT_MONITOR is None:
                _DEFAULT_MONITOR = PerfMonitor()
    return _DEFAULT_MONITOR


def reset_monitor(**kwargs: Any) -> PerfMonitor:
    """Replace the default PerfMonitor singleton (primarily for testing)."""
    global _DEFAULT_MONITOR
    with _DEFAULT_LOCK:
        _DEFAULT_MONITOR = PerfMonitor(**kwargs)
        return _DEFAULT_MONITOR


def sample_hardware(force: bool = False) -> dict[str, Any]:
    return get_monitor().sample_hardware(force=force)


def record_http(
    method: str,
    path: str,
    status: int,
    ms: float,
    response_bytes: int,
    not_modified: bool = False,
) -> dict[str, Any]:
    return get_monitor().record_http(
        method=method,
        path=path,
        status=status,
        ms=ms,
        response_bytes=response_bytes,
        not_modified=not_modified,
    )


def record_task_stage(
    task_id: Any,
    worker: str,
    model: str,
    status: str,
    cache_hit: bool = False,
    queue_wait_ms: float | None = None,
    classify_ms: float | None = None,
    preflight_ms: float | None = None,
    db_ms: float | None = None,
    gen_ms: float | None = None,
    total_ms: float | None = None,
    tokens: int = 0,
    ttft_ms: float | None = None,
) -> dict[str, Any]:
    return get_monitor().record_task_stage(
        task_id=task_id,
        worker=worker,
        model=model,
        status=status,
        cache_hit=cache_hit,
        queue_wait_ms=queue_wait_ms,
        classify_ms=classify_ms,
        preflight_ms=preflight_ms,
        db_ms=db_ms,
        gen_ms=gen_ms,
        total_ms=total_ms,
        tokens=tokens,
        ttft_ms=ttft_ms,
    )


def snapshot(
    sample_hw: bool = True,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return get_monitor().snapshot(sample_hw=sample_hw, extra=extra)
