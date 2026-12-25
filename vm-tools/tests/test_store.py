"""Tests for SqliteStore as used by vm-tools: default path, migrations, permissions."""

from __future__ import annotations

import contextlib
import sqlite3

from shared import CURRENT_SCHEMA_VERSION, SqliteStore, migrate


def test_default_path_is_state_dir_state_db(tmp_path, monkeypatch):
    monkeypatch.setenv("VM_STATE_DIR", str(tmp_path / "state"))
    assert SqliteStore().db_path == tmp_path / "state" / "state.db"


def test_store_needs_a_migrated_db(tmp_path):
    store = SqliteStore(tmp_path / "state" / "state.db")
    assert store.schema_version() == 0  # untouched db: the runner owns migration
    assert migrate(store.db_path)["applied"] == [1, 2]
    assert store.schema_version() == CURRENT_SCHEMA_VERSION == 2


def test_watcher_shape_of_store(tmp_path):
    """The shapes watch.py / start_work will read: password, pin, runs."""
    store = SqliteStore(tmp_path / "state" / "state.db")
    migrate(store.db_path)

    store.set_state("opencode_password", "pw")
    store.set_state("boot_id", "b-77")
    assert store.get_state("opencode_password") == "pw"
    assert store.get_state("boot_id") == "b-77"

    store.set_pin(9999.0, "b-77")
    assert store.get_pin() == {"expiry": 9999.0, "boot_id": "b-77"}
    store.set_pin(0.0, "b-78")  # clear-pin: expired + stale boot
    assert store.get_pin() == {"expiry": 0.0, "boot_id": "b-78"}

    assert store.add_run(1.0, 2.0, "idle", 1.25, 1.25, "[]") == {"id": 1}
    runs = store.list_runs()
    assert [(r["started_at"], r["stopped_at"], r["reason"]) for r in runs] == [(1.0, 2.0, "idle")]


def test_permissions_and_wal(tmp_path):
    path = tmp_path / "state" / "state.db"
    migrate(path)
    store = SqliteStore(path)
    store.set_state("k", "v")  # every operation re-applies the modes
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"