"""Compatibility import for the relocated scheduler manager module."""

import sys
from importlib import import_module

_module = import_module("hecate.execution.scheduling.manager")

sys.modules[__name__] = _module
