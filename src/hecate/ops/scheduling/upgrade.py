"""Compatibility import for the relocated scheduler upgrade module."""

import sys
from importlib import import_module

_module = import_module("hecate.execution.scheduling.upgrade")

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_module.main())

sys.modules[__name__] = _module
