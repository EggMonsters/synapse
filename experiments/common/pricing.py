"""Shared pricing configuration loader and fingerprint builder for cloud experiments."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any


def read_pricing(
    path: str | Path, expected_model: str | None = None, *, max_rate: float = sys.float_info.max
) -> dict[str, Any]:
    """Validate the shared pricing fields while preserving the original JSON values."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取计价配置 {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("计价配置根对象必须是 JSON 对象")
    model = data.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("计价配置缺少有效 model 字段")
    if expected_model and model != expected_model:
        raise ValueError(f"计价配置 model={model!r} 与所选端点模型 {expected_model!r} 不匹配")
    source = data.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("计价配置缺少非空 source 字段")
    result = {"model": model, "source": source}
    for section in ("peak_usd_per_1m", "offpeak_usd_per_1m"):
        obj = data.get(section)
        if not isinstance(obj, dict):
            raise ValueError(f"计价配置缺少 {section}")
        rates = {}
        for key in ("cache_hit", "cache_miss", "output"):
            val = obj.get(key)
            # Check the bounds before converting integers that may exceed float range.
            if type(val) not in (int, float) or not 0 <= val <= max_rate or not math.isfinite(val):
                raise ValueError(f"计价配置 {section}.{key} 必须是非负有限数字且不超过 {max_rate}")
            rates[key] = val
        result[section] = rates
    return result


def load_pricing(path: str | Path, expected_model: str | None = None) -> dict[str, Any]:
    """Normalize values for EXP-004/005 cost tracking and checkpoint fingerprints."""
    data = read_pricing(path, expected_model)
    return {
        "model": data["model"],
        "source": data["source"].strip(),
        "peak_usd_per_1m": {k: float(data["peak_usd_per_1m"][k]) for k in ("cache_hit", "cache_miss", "output")},
        "offpeak_usd_per_1m": {k: float(data["offpeak_usd_per_1m"][k]) for k in ("cache_hit", "cache_miss", "output")},
    }


def build_pricing_fingerprint(pricing: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a deterministic pricing fingerprint stored in experiment checkpoints."""
    if not pricing:
        return None
    return {
        "model": pricing.get("model"),
        "source": pricing.get("source"),
        "peak_usd_per_1m": pricing.get("peak_usd_per_1m"),
        "offpeak_usd_per_1m": pricing.get("offpeak_usd_per_1m"),
    }
