"""Compatibility alias pointing to ``synapse_core.telemetry.alpha_research``."""

import sys
import synapse_core.telemetry.alpha_research as _impl

sys.modules[__name__] = _impl
