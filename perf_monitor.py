"""Compatibility alias pointing to ``synapse_core.telemetry.perf_monitor``."""

import sys
import synapse_core.telemetry.perf_monitor as _impl

sys.modules[__name__] = _impl
