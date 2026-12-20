"""Compatibility import for the relocated scheduler service module."""

import sys
from importlib import import_module

_module = import_module("hecate.execution.scheduling.service")

sys.modules[__name__] = _module
