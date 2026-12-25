"""Where the VM state DB lives and which schema version it should have."""

from __future__ import annotations

import os
from pathlib import Path

# Bumped together with a new ``migrations/mNNNN_*.py`` module.
CURRENT_SCHEMA_VERSION = 2

DEFAULT_STATE_DIR = Path("/data/state")
DEFAULT_SUMMARIES_DIR = Path("/data/summaries")
DB_FILENAME = "state.db"


def default_state_dir() -> Path:
    """``$VM_STATE_DIR`` (default ``/data/state``), read at call time."""
    return Path(os.environ.get("VM_STATE_DIR") or DEFAULT_STATE_DIR)


def default_summaries_dir() -> Path:
    """``$VM_SUMMARIES_DIR`` (default ``/data/summaries``), read at call time.

    Agent-written ``*.md`` summaries live here; migration m0002 backfills
    them into the ``summaries`` table.
    """
    return Path(os.environ.get("VM_SUMMARIES_DIR") or DEFAULT_SUMMARIES_DIR)


def default_db_path() -> Path:
    """``<state dir>/state.db``."""
    return default_state_dir() / DB_FILENAME


# The VM's default location, for convenience. Code that runs in a process
# where ``VM_STATE_DIR`` may change (or tests) calls ``default_db_path()``.
DEFAULT_DB_PATH = default_db_path()
