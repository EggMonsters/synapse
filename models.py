"""Compatibility facade delegating to ``synapse_core.providers`` and ``synapse_core.scheduling``."""

from __future__ import annotations

import os

import synapse_core.providers.adapter as _adapter
import synapse_core.providers.discovery as _discovery
from synapse_core.context.prompt_builder import GUIDES
from synapse_core.providers.http import DirectOnly, request_json as request
import synapse_core.scheduling.judge as _judge
from synapse_core.scheduling.judge import (
    CONFIDENCE_MIN,
    MARGIN_CONFIDENCE_MIN,
    MARGIN_MIN,
    clear_decision_margin,
    decision_margin,
    jev_accept,
    pop_decision_margin,
)
from synapse_core.scheduling.rules import EFFORTS, KINDS, route, rule_kind

BASE = os.getenv("SYNAPSE_MODEL_URL", "").rstrip("/")
MODEL = os.getenv("SYNAPSE_MODEL", "")
JEV = os.getenv("SYNAPSE_JEV_URL", "").rstrip("/")


def model_catalog(provider):
    return _discovery.model_catalog(provider, request_fn=request)


def discover(provider):
    return _discovery.discover(provider, request_fn=request)


def judge_online(provider):
    return _discovery.judge_online(provider, request_fn=request)


def chat(provider, messages, effort, cap, timeout, temperature=None):
    return _adapter.chat(
        provider,
        messages,
        effort,
        cap,
        timeout,
        temperature=temperature,
        request_fn=request,
        discover_fn=discover,
    )


def decision(prompt, timeout, provider):
    return _judge.decision(prompt, timeout, provider, request_fn=request, chat_fn=chat)


def generate(task, context, provider, *, output_cap=None):
    return _adapter.generate(task, context, provider, output_cap=output_cap, chat_fn=chat)


__all__ = [
    "BASE",
    "CONFIDENCE_MIN",
    "DirectOnly",
    "EFFORTS",
    "GUIDES",
    "JEV",
    "KINDS",
    "MARGIN_CONFIDENCE_MIN",
    "MARGIN_MIN",
    "MODEL",
    "chat",
    "clear_decision_margin",
    "decision",
    "decision_margin",
    "discover",
    "generate",
    "jev_accept",
    "judge_online",
    "model_catalog",
    "pop_decision_margin",
    "request",
    "route",
    "rule_kind",
]
