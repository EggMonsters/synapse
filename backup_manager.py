"""Compatibility alias pointing to ``synapse_core.storage.backup``."""

import sys
import synapse_core.storage.backup as _impl

sys.modules[__name__] = _impl
