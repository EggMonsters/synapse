"""Compatibility alias pointing to ``synapse_core.cli.client``."""

import sys
import synapse_core.cli.client as _impl

sys.modules[__name__] = _impl
