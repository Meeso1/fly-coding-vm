"""Shared VM state: the ``StateStore`` interface, ``SqliteStore`` and migrations.

``shared`` is imported by both ``vm-tools`` (on the VM) and ``vibectl``
(local, through its ``ExecStore`` adapter). Nothing here logs or prints.
"""

from __future__ import annotations

# Importing the migrations package runs pkgutil discovery: every
# ``mNNNN_*.py`` module self-registers via ``add_migration()``. The public
# ``migrations()`` function below is bound afterwards, so the package
# attribute ``shared.migrations`` is the function (use
# ``from shared.migrations import m0001_initial`` to reach a module).
from . import migrations as _migrations  # noqa: F401  (side effect: discovery)
from .interface import StateStore
from .migrate import add_migration, migrate, migrations
from .schema import CURRENT_SCHEMA_VERSION, DEFAULT_DB_PATH
from .store import SqliteStore

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "DEFAULT_DB_PATH",
    "StateStore",
    "SqliteStore",
    "add_migration",
    "migrate",
    "migrations",
]
