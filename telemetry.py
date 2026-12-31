"""Compatibility alias pointing to ``synapse_core.telemetry.telemetry_core``."""

import sys
import synapse_core.telemetry.telemetry_core as _impl

sys.modules[__name__] = _impl
