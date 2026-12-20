"""Compatibility import for the relocated scheduler retirement module."""

import sys
from importlib import import_module

_module = import_module("hecate.execution.scheduling.retirement")

sys.modules[__name__] = _module
