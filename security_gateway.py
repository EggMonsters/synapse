"""Compatibility alias pointing to ``synapse_core.verification.security``."""

import sys
import synapse_core.verification.security as _impl

sys.modules[__name__] = _impl
