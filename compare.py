"""Compatibility alias for ``experiments.benchmarks.compare``."""

import sys as _sys

import experiments.benchmarks.compare as _impl

_sys.modules[__name__] = _impl
