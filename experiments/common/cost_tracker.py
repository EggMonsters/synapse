"""Conservative pre-call cost tracking, hard budget guardrails, and resilient chat retries."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import experiments.common.checkpoint as checkpoint_mod
import synapse_core.providers.adapter as adapter_mod


class BudgetExceededError(RuntimeError):
    """Raised when conservative spend reaches or would exceed ``--max-usd``."""


def estimate_messages_max_prompt_tokens(messages: list[dict[str, str]]) -> int:
    """Strict conservative upper bound on prompt tokens before sending a paid request."""
    total_chars = sum(len(str(m.get("role") or "")) + len(str(m.get("content") or "")) for m in messages)
    return math.ceil(total_chars * 1.5) + 256


@dataclass
class CostTracker:
    """Conservative usage-estimated cost tracker with pre-call reservation and retry accounting."""

    pricing: dict[str, Any] | None = None
    max_usd: float = 0.0
    is_remote: bool = False

    calls: int = 0
    failed_calls: int = 0
    missing_cache_calls: int = 0
    missing_usage_calls: int = 0
    prompt_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    reserved_unaccounted_usd: float = 0.0
    role_breakdown: dict[str, dict[str, int]] = field(default_factory=dict)

    def _usd_from_totals(self, hit: int, miss: int, pt: int, out: int, rates: dict[str, float], *, use_cache: bool) -> float:
        in_cost = (hit * rates["cache_hit"] + miss * rates["cache_miss"]) if use_cache else (pt * rates["cache_miss"])
        return (in_cost + out * rates["output"]) / 1_000_000.0

    def estimate_worst_case_call_usd(self, est_prompt_tokens: int, max_output_tokens: int) -> float:
        if not self.pricing:
            return 0.0
        pt = max(0, int(est_prompt_tokens))
        out = max(0, int(max_output_tokens))
        return self._usd_from_totals(0, pt, pt, out, self.pricing["peak_usd_per_1m"], use_cache=False)

    @property
    def peak_usd(self) -> float:
        if not self.pricing:
            return 0.0
        return self._usd_from_totals(
            self.cache_hit_tokens, self.cache_miss_tokens, self.prompt_tokens,
            self.completion_tokens, self.pricing["peak_usd_per_1m"], use_cache=True,
        )

    @property
    def peak_usd_committed(self) -> float:
        return self.peak_usd + self.reserved_unaccounted_usd

    @property
    def offpeak_usd(self) -> float:
        if not self.pricing:
            return 0.0
        return self._usd_from_totals(
            self.cache_hit_tokens, self.cache_miss_tokens, self.prompt_tokens,
            self.completion_tokens, self.pricing["offpeak_usd_per_1m"], use_cache=True,
        )

    @property
    def peak_usd_without_cache(self) -> float:
        if not self.pricing:
            return 0.0
        return self._usd_from_totals(
            self.cache_hit_tokens, self.cache_miss_tokens, self.prompt_tokens,
            self.completion_tokens, self.pricing["peak_usd_per_1m"], use_cache=False,
        )

    @property
    def exceeded(self) -> bool:
        return bool(self.is_remote and self.max_usd > 0 and self.peak_usd_committed >= self.max_usd)

    def check_before_call(self, *, est_prompt_tokens: int = 0, max_output_tokens: int = 0) -> float:
        """Enforce pre-call hard budget cap using conservative worst-case reservation."""
        worst_call = self.estimate_worst_case_call_usd(est_prompt_tokens, max_output_tokens)
        if not (self.is_remote and self.max_usd > 0):
            return worst_call
        if self.peak_usd_committed >= self.max_usd:
            raise BudgetExceededError(
                f"已触发硬性费用上限：累计保守估算 ${self.peak_usd_committed:.6f} >= --max-usd ${self.max_usd:.6f}"
            )
        if worst_call > 0 and (self.peak_usd_committed + worst_call) > self.max_usd:
            raise BudgetExceededError(
                f"请求前保守预留拦截：已用 ${self.peak_usd_committed:.6f} + 本次最坏估算 ${worst_call:.6f} "
                f"= ${self.peak_usd_committed + worst_call:.6f} > --max-usd ${self.max_usd:.6f}"
            )
        return worst_call

    def reserve_uncertain_failure(self, est_prompt_tokens: int, max_output_tokens: int) -> float:
        """Account conservatively for a failed/timed-out paid call whose provider billing is uncertain."""
        self.failed_calls += 1
        reserve = self.estimate_worst_case_call_usd(est_prompt_tokens, max_output_tokens)
        if self.is_remote and reserve > 0:
            self.reserved_unaccounted_usd += reserve
        return reserve

    def record(
        self,
        usage: dict[str, int | None],
        *,
        role: str = "worker",
        failed: bool = False,
        est_prompt_tokens: int = 0,
        max_output_tokens: int = 0,
    ) -> dict[str, float | None]:
        self.calls += 1
        if failed:
            self.failed_calls += 1
        raw_pt = usage.get("prompt_tokens")
        raw_ct = usage.get("completion_tokens")
        usage_missing = (
            raw_pt is None or isinstance(raw_pt, bool) or not isinstance(raw_pt, int) or raw_pt < 0
            or raw_ct is None or isinstance(raw_ct, bool) or not isinstance(raw_ct, int) or raw_ct < 0
        )
        if usage_missing:
            self.missing_usage_calls += 1
            if self.is_remote and self.pricing:
                self.reserved_unaccounted_usd += self.estimate_worst_case_call_usd(est_prompt_tokens, max_output_tokens)
        pt = int(raw_pt) if (isinstance(raw_pt, int) and not isinstance(raw_pt, bool) and raw_pt >= 0) else 0
        ct = int(raw_ct) if (isinstance(raw_ct, int) and not isinstance(raw_ct, bool) and raw_ct >= 0) else 0
        raw_rt = usage.get("reasoning_tokens")
        rt = int(raw_rt) if (isinstance(raw_rt, int) and not isinstance(raw_rt, bool) and raw_rt >= 0) else 0
        raw_hit = usage.get("cached_tokens")
        if raw_hit is None or isinstance(raw_hit, bool) or not isinstance(raw_hit, int) or raw_hit < 0 or raw_hit > pt:
            if pt > 0:
                self.missing_cache_calls += 1
            hit, miss = 0, pt
        else:
            hit, miss = int(raw_hit), max(0, pt - int(raw_hit))

        self.prompt_tokens += pt
        self.cache_hit_tokens += hit
        self.cache_miss_tokens += miss
        self.completion_tokens += ct
        self.reasoning_tokens += rt

        rb = self.role_breakdown.setdefault(
            role,
            {"calls": 0, "prompt_tokens": 0, "cache_hit_tokens": 0, "cache_miss_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0},
        )
        rb["calls"] += 1
        rb["prompt_tokens"] += pt
        rb["cache_hit_tokens"] += hit
        rb["cache_miss_tokens"] += miss
        rb["completion_tokens"] += ct
        rb["reasoning_tokens"] += rt

        if not self.pricing:
            return {"peak_usd": None, "offpeak_usd": None}
        return {
            "peak_usd": round(self._usd_from_totals(hit, miss, pt, ct, self.pricing["peak_usd_per_1m"], use_cache=True), 6),
            "offpeak_usd": round(self._usd_from_totals(hit, miss, pt, ct, self.pricing["offpeak_usd_per_1m"], use_cache=True), 6),
        }

    def restore_record(self, rec: dict[str, Any], *, role: str = "worker", require_usage: bool = False) -> None:
        """Restore a request (and any per-attempt retry reserves) from a checkpoint without double-counting."""
        for ev in rec.get("retry_events") or ():
            if ev.get("uncertain_billing"):
                self.reserve_uncertain_failure(int(ev.get("est_prompt_tokens") or 0), int(ev.get("max_output_tokens") or 0))
            else:
                self.failed_calls += 1
        if rec.get("failed_only"):
            return
        raw_pt = rec.get("prompt_tokens")
        raw_ct = rec.get("completion_tokens")
        missing = (
            raw_pt is None or isinstance(raw_pt, bool) or not isinstance(raw_pt, int) or raw_pt < 0
            or raw_ct is None or isinstance(raw_ct, bool) or not isinstance(raw_ct, int) or raw_ct < 0
        )
        if missing:
            self.missing_usage_calls += 1
            if require_usage:
                raise checkpoint_mod.ResumeMismatchError("检查点存在缺失用量的已执行付费请求，禁止继续付费续跑")
        self.record(rec, role=role)

    def to_dict(self) -> dict[str, Any]:
        peak = self.peak_usd if self.pricing else None
        peak_committed = self.peak_usd_committed if self.pricing else None
        off = self.offpeak_usd if self.pricing else None
        no_cache = self.peak_usd_without_cache if self.pricing else None
        role_costs = {}
        for role, rb in self.role_breakdown.items():
            entry = dict(rb)
            if self.pricing:
                entry["peak_usd"] = round(
                    self._usd_from_totals(rb["cache_hit_tokens"], rb["cache_miss_tokens"], rb["prompt_tokens"], rb["completion_tokens"], self.pricing["peak_usd_per_1m"], use_cache=True), 6
                )
                entry["offpeak_usd"] = round(
                    self._usd_from_totals(rb["cache_hit_tokens"], rb["cache_miss_tokens"], rb["prompt_tokens"], rb["completion_tokens"], self.pricing["offpeak_usd_per_1m"], use_cache=True), 6
                )
            role_costs[role] = entry
        return {
            "is_remote": self.is_remote,
            "max_usd": self.max_usd if self.is_remote else None,
            "exceeded": self.exceeded,
            "cap_policy": "pre_call_conservative_reservation" if self.is_remote else "local_unpriced",
            "pricing_source": self.pricing["source"] if self.pricing else None,
            "billing_status": "usage_estimated_unreconciled" if self.pricing else "local_unpriced",
            "calls": self.calls,
            "failed_calls": self.failed_calls,
            "missing_cache_calls": self.missing_cache_calls,
            "missing_usage_calls": self.missing_usage_calls,
            "prompt_tokens": self.prompt_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "reserved_unaccounted_usd": round(self.reserved_unaccounted_usd, 6) if self.pricing else None,
            "peak_usd": round(peak, 6) if peak is not None else None,
            "peak_usd_committed": round(peak_committed, 6) if peak_committed is not None else None,
            "offpeak_usd": round(off, 6) if off is not None else None,
            "peak_usd_without_cache": round(no_cache, 6) if no_cache is not None else None,
            "peak_cache_savings_usd": round(no_cache - peak, 6) if (no_cache is not None and peak is not None) else None,
            "by_role": role_costs,
        }


def chat_resilient_with_events(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    effort: str,
    max_tokens: int,
    timeout: int,
    *,
    temperature: float | None = 0,
    is_remote: bool = False,
    cost_trackers: tuple[CostTracker, ...] = (),
    chat_fn: Callable[..., dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Retry transient cloud HTTP 5xx/429/network errors, returning ``(response, retry_events)``."""
    max_tries = 4 if is_remote else 1
    est_pt = estimate_messages_max_prompt_tokens(messages)
    attempt_failures: list[dict[str, Any]] = []
    last_exc: Exception | None = None
    caller = chat_fn or adapter_mod.chat
    sleeper = sleep_fn or time.sleep

    for attempt in range(1, max_tries + 1):
        try:
            for ct in cost_trackers:
                ct.check_before_call(est_prompt_tokens=est_pt, max_output_tokens=max_tokens)
        except BudgetExceededError as exc:
            if attempt_failures:
                setattr(exc, "retry_events", list(attempt_failures))
            raise
        try:
            resp = caller(provider, messages, effort, max_tokens, timeout, temperature=temperature)
            return resp, attempt_failures
        except BudgetExceededError as exc:
            if attempt_failures:
                setattr(exc, "retry_events", list(attempt_failures))
            raise
        except (RuntimeError, OSError, TimeoutError) as exc:
            last_exc = exc
            msg = str(exc)
            uncertain_billing = isinstance(exc, TimeoutError) or any(
                tok in msg.lower() for tok in ("timed out", "timeout", "connection", "remote end closed")
            )
            reserve_usd = 0.0
            if uncertain_billing:
                for ct in cost_trackers:
                    r_val = ct.reserve_uncertain_failure(est_pt, max_tokens)
                    if r_val > reserve_usd:
                        reserve_usd = r_val
            else:
                for ct in cost_trackers:
                    ct.failed_calls += 1
            attempt_failures.append(
                {
                    "attempt": attempt,
                    "error": f"{type(exc).__name__}: {exc}",
                    "uncertain_billing": uncertain_billing,
                    "est_prompt_tokens": est_pt,
                    "max_output_tokens": max_tokens,
                    "reserved_usd": round(reserve_usd, 6),
                }
            )
            retryable = any(
                code in msg
                for code in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "HTTP 429", "timed out", "timeout", "Connection")
            )
            if attempt < max_tries and retryable:
                sleeper(2 * attempt)
                continue
            setattr(exc, "retry_events", list(attempt_failures))
            raise
    raise last_exc  # pragma: no cover


def chat_resilient(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    effort: str,
    max_tokens: int,
    timeout: int,
    *,
    temperature: float | None = 0,
    is_remote: bool = False,
    cost_trackers: tuple[CostTracker, ...] = (),
    chat_fn: Callable[..., dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Retry transient cloud HTTP 5xx/429/network errors with strict per-attempt budget checks."""
    resp, _ = chat_resilient_with_events(
        provider, messages, effort, max_tokens, timeout,
        temperature=temperature, is_remote=is_remote, cost_trackers=cost_trackers,
        chat_fn=chat_fn, sleep_fn=sleep_fn,
    )
    return resp
