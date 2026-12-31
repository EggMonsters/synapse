"""Compatibility facade delegating to ``synapse_core.scheduling.scheduler``."""

from __future__ import annotations

import models
import providers
import synapse_core.scheduling.scheduler as _sched
from synapse_core.scheduling.scheduler import shortcut


class Scheduler(_sched.Scheduler):
    """Compat subclass wiring module-level ``models.decision`` and ``providers.*`` patches."""

    def __init__(self, engine):
        super().__init__(
            engine,
            decision_fn=lambda prompt, deadline, judge: models.decision(prompt, deadline, judge),
            resolve_provider_fn=lambda config, key: providers.resolve(config, key),
            available_providers_fn=lambda config: providers.available(config),
        )


__all__ = ["Scheduler", "shortcut"]
