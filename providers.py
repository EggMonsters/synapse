"""Compatibility facade delegating to ``synapse_core.providers.config``."""

from __future__ import annotations

import models
import synapse_core.providers.config as _cfg
from synapse_core.common import is_loopback_url
from synapse_core.providers.config import (
    SCHEDULING_MODES,
    STRATEGY_MODES,
    clean,
    clean_limits,
    default_limits,
    env_secret,
    init,
    load,
    protect,
    with_key,
)


def builtin_endpoints(config):
    return _cfg.builtin_endpoints(config, env_base=models.BASE, env_model=models.MODEL, env_jev=models.JEV)


def available(config):
    return _cfg.available(config, env_base=models.BASE, env_model=models.MODEL, env_jev=models.JEV)


def public(config):
    return _cfg.public(config, available_fn=available)


def list_models(config, data):
    return _cfg.list_models(config, data, available_fn=available, catalog_fn=models.model_catalog)


def resolve(config, key):
    return _cfg.resolve(config, key, available_fn=available)


def change(db, action, data):
    return _cfg.change(db, action, data, available_fn=available)


def test(config, data):
    return _cfg.test(config, data, available_fn=available, decision_fn=models.decision, chat_fn=models.chat)


__all__ = [
    "SCHEDULING_MODES",
    "STRATEGY_MODES",
    "available",
    "builtin_endpoints",
    "change",
    "clean",
    "clean_limits",
    "default_limits",
    "env_secret",
    "init",
    "is_loopback_url",
    "list_models",
    "load",
    "protect",
    "public",
    "resolve",
    "test",
    "with_key",
]
