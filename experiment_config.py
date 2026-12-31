"""Compatibility alias for ``experiments.common.config``."""

import sys as _sys

import experiments.common.config as _impl

_sys.modules[__name__] = _impl
