"""Migration modules ``mNNNN_<name>.py``: discovered and imported via pkgutil.

Importing this package imports every module whose name matches
``mNNNN_*.py``; each one self-registers with ``add_migration`` so there is
no manual registry list. A shipped migration is never edited: add the next
version instead.
"""

from __future__ import annotations

import pkgutil
import re
from importlib import import_module

_NAME = re.compile(r"^m\d{4}_[a-z0-9_]+$")


def discover() -> list[str]:
    """Import every ``mNNNN_*.py`` module in this package; return their names."""
    names: list[str] = []
    for info in pkgutil.iter_modules(__path__):
        if not info.ispkg and _NAME.match(info.name):
            import_module(f"{__name__}.{info.name}")
            names.append(info.name)
    return names


DISCOVERED = discover()
