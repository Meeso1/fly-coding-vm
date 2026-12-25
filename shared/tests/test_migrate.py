"""Tests for the migration runner: transaction, validation, concurrency, discovery."""

from __future__ import annotations

import contextlib
import importlib
import sqlite3
import threading

import pytest

from shared import CURRENT_SCHEMA_VERSION, SqliteStore, migrate
from shared.migrations import DISCOVERED

migrate_module = importlib.import_module("shared.migrate")
db_module = importlib.import_module("shared.db")

ALL_TABLES = {
    "schema_version",
    "state",
    "tokens",
    "work_items",
    "work_item_sessions",
    "failures",
    "metric_runs",
    "summaries",
}


def _noop(conn: sqlite3.Connection) -> None:
    pass


def _version(path) -> int:
    return SqliteStore(path).schema_version()


def _rows(path, sql: str) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


# --- shipped migrations -----------------------------------------------------


def test_fresh_db_applies_every_shipped_migration(tmp_path):
    result = migrate(tmp_path / "state.db")
    assert result == {"schema_version": 2, "applied": [1, 2]}
    assert result["schema_version"] == CURRENT_SCHEMA_VERSION


def test_migrate_is_idempotent(tmp_path):
    path = tmp_path / "state.db"
    migrate(path)
    assert migrate(path) == {"schema_version": 2, "applied": []}


def test_all_tables_created(tmp_path):
    path = tmp_path / "state.db"
    migrate(path)
    names = {row[0] for row in _rows(path, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert names == ALL_TABLES


def test_shipped_migrations_are_discovered_and_contiguous():
    assert [version for version, _ in migrate_module.migrations()] == [1, 2]
    assert {"m0001_initial", "m0002_backfill"} <= set(DISCOVERED)
    assert CURRENT_SCHEMA_VERSION == migrate_module.migrations()[-1][0]


def test_default_path_comes_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("VM_STATE_DIR", str(tmp_path / "vmstate"))
    assert migrate()["schema_version"] == 2
    assert (tmp_path / "vmstate" / "state.db").is_file()
    assert SqliteStore().db_path == tmp_path / "vmstate" / "state.db"


# --- single transaction ----------------------------------------------------


def test_failing_migration_rolls_back_to_previous_version(tmp_path, registry):
    path = tmp_path / "state.db"
    registry[1] = lambda conn: conn.execute("CREATE TABLE t (x INTEGER)")
    migrate(path)

    def broken(conn: sqlite3.Connection) -> None:
        conn.execute("INSERT INTO t VALUES (1)")
        raise RuntimeError("boom")

    registry[2] = broken
    with pytest.raises(RuntimeError, match="boom"):
        migrate(path)
    assert _version(path) == 1
    assert _rows(path, "SELECT * FROM t") == []


def test_failing_first_migration_rolls_back_everything(tmp_path, registry):
    path = tmp_path / "state.db"

    def broken(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE t (x INTEGER)")
        raise RuntimeError("boom")

    registry[1] = broken
    with pytest.raises(RuntimeError, match="boom"):
        migrate(path)
    assert _version(path) == 0  # schema_version table itself was rolled back
    assert _rows(path, "SELECT name FROM sqlite_master WHERE type = 'table'") == []


def test_runner_uses_begin_immediate_and_commits(tmp_path, monkeypatch):
    statements: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)
    migrate(tmp_path / "state.db")
    assert any(sql.startswith("BEGIN IMMEDIATE") for sql in statements)
    assert "COMMIT" in statements
    assert "ROLLBACK" not in statements


def test_never_uses_executescript(tmp_path, monkeypatch):
    class NoExecutescript(sqlite3.Connection):
        def executescript(self, *args, **kwargs):
            raise AssertionError("executescript implicitly commits the transaction")

    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=NoExecutescript, **k)
    )
    assert migrate(tmp_path / "state.db")["schema_version"] == 2
    with pytest.raises(AssertionError), contextlib.closing(real_connect(":memory:", factory=NoExecutescript)) as conn:
        conn.executescript("SELECT 1")


# --- version validation ----------------------------------------------------


def test_versions_must_start_at_one(registry):
    registry[2] = _noop
    with pytest.raises(ValueError, match="start at 1"):
        migrate_module.migrations()


def test_gap_is_rejected(registry):
    registry[1] = _noop
    registry[3] = _noop
    with pytest.raises(ValueError, match="contiguous"):
        migrate_module.migrations()


def test_duplicate_version_is_rejected(registry):
    migrate_module.add_migration(1, _noop)
    with pytest.raises(ValueError, match="duplicate"):
        migrate_module.add_migration(1, _noop)


def test_migrations_are_sorted(registry):
    registry[2] = _noop
    registry[1] = _noop
    assert [version for version, _ in migrate_module.migrations()] == [1, 2]


# --- concurrency, storage settings ----------------------------------------


def test_concurrent_runners_serialize(tmp_path):
    """Fresh and already-migrated DBs: every runner succeeds, each step applies once."""
    path = tmp_path / "state.db"
    for fresh in (True, False):
        results: list[dict] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                results.append(migrate(path))
            except BaseException as exc:  # pragma: no cover - reported through the assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert all(result["schema_version"] == 2 for result in results)
        applied = sorted(v for result in results for v in result["applied"])
        assert applied == ([1, 2] if fresh else [])  # no step applied twice
        fresh = False


def test_runner_retries_when_the_write_lock_bypasses_the_busy_timeout(tmp_path, monkeypatch):
    """``BEGIN IMMEDIATE`` reporting "locked" at once (no busy-timeout wait) is retried."""
    attempts: list[str] = []

    class LockedTwice(sqlite3.Connection):
        locked = 2

        def execute(self, sql, *args, **kwargs):
            if sql.startswith("BEGIN IMMEDIATE"):
                attempts.append(sql)
                if type(self).locked > 0:
                    type(self).locked -= 1
                    raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args, **kwargs)

    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=LockedTwice, **k)
    )
    monkeypatch.setattr(db_module, "LOCK_SLEEP_S", 0)  # no real waiting in a test
    assert migrate(tmp_path / "state.db") == {"schema_version": 2, "applied": [1, 2]}
    assert attempts == ["BEGIN IMMEDIATE"] * 3


def test_runner_gives_up_on_a_persistently_locked_db(tmp_path, monkeypatch):
    class LockedForever(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith("BEGIN IMMEDIATE"):
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args, **kwargs)

    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=LockedForever, **k)
    )
    monkeypatch.setattr(db_module, "LOCK_SLEEP_S", 0)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        migrate(tmp_path / "state.db")
    assert _version(tmp_path / "state.db") == 0  # nothing was applied


def test_other_errors_on_begin_are_not_retried(tmp_path, monkeypatch):
    class BadBegin(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith("BEGIN IMMEDIATE"):
                raise sqlite3.OperationalError("cannot start a transaction within a transaction")
            return super().execute(sql, *args, **kwargs)

    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=BadBegin, **k))
    with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
        migrate(tmp_path / "state.db")


def test_wal_pragma_is_retried_when_another_runner_holds_the_lock(tmp_path, monkeypatch):
    """The journal-mode switch bypasses the busy timeout (the real-world race)."""
    attempts: list[str] = []

    class LockedTwice(sqlite3.Connection):
        locked = 2

        def execute(self, sql, *args, **kwargs):
            if "journal_mode=WAL" in sql:
                attempts.append(sql)
                if type(self).locked > 0:
                    type(self).locked -= 1
                    raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args, **kwargs)

    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=LockedTwice, **k)
    )
    monkeypatch.setattr(db_module, "LOCK_SLEEP_S", 0)
    with db_module.connect(tmp_path / "state.db") as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert attempts == ["PRAGMA journal_mode=WAL"] * 3


def test_wal_pragma_gives_up_when_the_lock_never_frees(tmp_path, monkeypatch):
    class LockedForever(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "journal_mode=WAL" in sql:
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args, **kwargs)

    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=LockedForever, **k)
    )
    monkeypatch.setattr(db_module, "LOCK_SLEEP_S", 0)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        with db_module.connect(tmp_path / "state.db"):
            pass  # pragma: no cover - connect raises before yielding


def test_wal_mode_and_private_permissions(tmp_path):
    path = tmp_path / "state" / "state.db"
    migrate(path)
    assert path.stat().st_mode & 0o777 == db_module.FILE_MODE == 0o600
    assert path.parent.stat().st_mode & 0o777 == db_module.DIR_MODE == 0o700
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
