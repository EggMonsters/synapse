"""Shared local GPU sampling and loopback inference-engine metadata probing."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

from synapse_core.common import is_loopback_url


def sample_gpu_telemetry(*, which_fn=None, run_fn=None) -> dict[str, Any] | None:
    """Sample local GPU VRAM, temperature, and power draw via ``nvidia-smi`` (best-effort)."""
    smi = (which_fn or shutil.which)("nvidia-smi")
    if not smi and os.name != "nt":
        wsl_smi = Path("/usr/lib/wsl/lib/nvidia-smi")
        if wsl_smi.is_file():
            smi = str(wsl_smi)
    if not smi:
        return None
    try:
        res = (run_fn or subprocess.run)(
            [
                smi,
                "--query-gpu=name,memory.total,memory.used,memory.free,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None
    if res.returncode != 0:
        return None
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    parts = [p.strip() for p in lines[0].split(",")]
    if len(parts) < 6:
        return None

    def _opt_int(val: str) -> int | None:
        try:
            v = float(val)
            return int(round(v)) if math.isfinite(v) else None
        except (ValueError, TypeError, OverflowError):
            return None

    def _opt_float(val: str) -> float | None:
        try:
            v = float(val)
            return round(v, 2) if math.isfinite(v) else None
        except (ValueError, TypeError, OverflowError):
            return None

    return {
        "gpu_name": parts[0],
        "vram_total_mib": _opt_int(parts[1]),
        "vram_used_mib": _opt_int(parts[2]),
        "vram_free_mib": _opt_int(parts[3]),
        "temp_c": _opt_float(parts[4]),
        "power_w": _opt_float(parts[5]),
    }


def safe_sample_gpu_telemetry(sampler=None) -> dict[str, Any] | None:
    """Best-effort wrapper ensuring GPU telemetry faults never abort delivery or cost accounting."""
    try:
        return (sampler or sample_gpu_telemetry)()
    except Exception:
        return None


def probe_local_engine_metadata(
    provider: dict[str, Any] | None,
    *,
    urlopen_fn=None,
) -> dict[str, Any]:
    """Query sanitized engine metadata (``/health`` and ``/v1/models``) from a loopback endpoint."""
    if not provider:
        return {}
    url = str(provider.get("url") or "").rstrip("/")
    if not url or not is_loopback_url(url):
        return {}
    root_url = url[:-3] if url.endswith("/v1") else url
    opener = urlopen_fn or urllib.request.urlopen
    meta: dict[str, Any] = {}
    try:
        with opener(root_url + "/health", timeout=2) as resp:
            h = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(h, dict):
            for dst, src in (
                ("engine_brand", "brand_name"),
                ("engine_version", "version"),
                ("model", "model"),
                ("model_display", "model_display"),
                ("kv_label", "kv_label"),
                ("kv_mb", "kv_mb"),
                ("spec_label", "spec_label"),
                ("gpu_name", "gpu_name"),
                ("gpu_memory_used_gb", "gpu_memory_used_gb"),
                ("gpu_memory_total_gb", "gpu_memory_total_gb"),
                ("max_seq", "max_seq"),
                ("last_decode_tok_s", "last_decode_tok_s"),
            ):
                if src in h and h[src] is not None:
                    meta[dst] = h[src]
    except Exception:
        pass
    try:
        with opener(url + "/models", timeout=2) as resp:
            mdata = json.loads(resp.read().decode("utf-8", errors="replace"))
        items = mdata.get("data") if isinstance(mdata, dict) else None
        if isinstance(items, list):
            target_model = str(provider.get("model") or "").strip()
            matched: dict[str, Any] | None = None
            if target_model:
                for item in items:
                    if isinstance(item, dict) and str(item.get("id") or "").strip() == target_model:
                        matched = item
                        break
            elif len(items) == 1 and isinstance(items[0], dict):
                matched = items[0]
            if matched is not None:
                for cw_key in ("context_window", "context_length", "max_model_len"):
                    cw = matched.get(cw_key)
                    if isinstance(cw, int) and not isinstance(cw, bool) and cw > 0:
                        meta["context_window"] = cw
                        break
    except Exception:
        pass
    return meta
