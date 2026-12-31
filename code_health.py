"""Compatibility alias pointing to ``synapse_core.verification.code_health``."""

import sys
import synapse_core.verification.code_health as _impl

sys.modules[__name__] = _impl
