"""Shared fixtures: a migrated temp DB, loose-file layout and an isolated registry."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from shared import SqliteStore, migrate

# ``shared.migrate``/``shared.migrations`` are the exported *functions*;
# the modules are reached through sys.modules (importlib) instead.
migrate_module = importlib.import_module("shared.migrate")


@pytest.fixture
def db_path(tmp_path):
    """A fully migrated DB under a private temp directory."""
    path = tmp_path / "state" / "state.db"
    result = migrate(path)
    assert result["applied"] == [1, 2]
    return path


@pytest.fixture
def store(db_path):
    return SqliteStore(db_path)


@pytest.fixture
def registry(monkeypatch):
    """Isolate the migration registry so a test can register its own versions."""
    fresh: dict[int, object] = {}
    monkeypatch.setattr(migrate_module, "_MIGRATIONS", fresh)
    return fresh


@pytest.fixture
def loose(tmp_path, monkeypatch):
    """A loose-file layout like the VM's /data, rooted at tmp_path.

    ``VM_STATE_DIR`` -> ``tmp_path/state`` (holds ``state.db`` too) and
    ``VM_SUMMARIES_DIR`` -> ``tmp_path/summaries``.
    """
    state = tmp_path / "state"
    summaries = tmp_path / "summaries"
    state.mkdir()
    summaries.mkdir()
    monkeypatch.setenv("VM_STATE_DIR", str(state))
    monkeypatch.setenv("VM_SUMMARIES_DIR", str(summaries))
    return SimpleNamespace(state=state, summaries=summaries, db=state / "state.db")
