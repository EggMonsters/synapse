"""Compatibility alias pointing to ``synapse_core.verification.gates``."""

import sys
import synapse_core.verification.gates as _impl

sys.modules[__name__] = _impl
