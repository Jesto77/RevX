# -*- coding: utf-8 -*-
"""Shift + Click entry point: opens the Smart Callout Manager (runs script.py in manager mode)."""
import os

_path = os.path.join(os.path.dirname(__file__), "script.py")
_ns = dict(globals())
_ns["__file__"] = _path
_ns["__name__"] = "__main__"
_ns["__shiftclick__"] = True

with open(_path, "rb") as _f:
    _src = _f.read()

exec(compile(_src, _path, "exec"), _ns)
