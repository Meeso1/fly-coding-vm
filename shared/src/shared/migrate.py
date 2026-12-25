"""Hand-rolled migration runner: one transaction, Python migrations.

``migrations/mNNNN_*.py`` modules call ``add_migration`` at import time, so
there is no registry list to maintain. ``migrate`` applies every pending
migration inside a single ``BEGIN IMMEDIATE`` transaction (DDL is
transactional in SQLite), updating ``schema_version`` after each step; any
exception rolls the whole run back and is re-raised.

``Connection.executescript()`` is never used: it implicitly commits the
pending transaction. Migrations use per-statement ``execute()`` only.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from .db import connect, retry_while_locked
from .schema import default_db_path

Migration = Callable[[sqlite3.Connection], None]

# The runner creates this table before the first migration runs (version 0 on
# a fresh DB), so m0001 must use the very same IF NOT EXISTS statement.
SCHEMA_VERSION_DDL = "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)"

_MIGRATIONS: dict[int, Migration] = {}


def add_migration(version: int, migrate: Migration) -> None:
    """Register ``migrate`` under ``version`` (called by migration modules)."""
    if version in _MIGRATIONS:
        raise ValueError(f"duplicate migration version {version}")
    _MIGRATIONS[version] = migrate


def migrations() -> list[tuple[int, Migration]]:
    """Registered ``(version, migrate)`` pairs, sorted by version.

    Versions must start at 1 and be contiguous; a gap (or a start other than
    1) raises ``ValueError``. Duplicates are rejected by ``add_migration``.
    """
    versions = sorted(_MIGRATIONS)
    if versions and versions[0] != 1:
        raise ValueError(f"migration versions must start at 1, got {versions}")
    if versions != list(range(1, len(versions) + 1)):
        raise ValueError(f"migration versions must be contiguous, got {versions}")
    return [(version, _MIGRATIONS[version]) for version in versions]


def migrate(db_path: str | Path | None = None) -> dict:
    """Apply all pending migrations to ``db_path`` (default ``$VM_STATE_DIR/state.db``).

    Returns ``{"schema_version": <version now>, "applied": [versions...]}``.
    Idempotent: a second run applies nothing. Any exception rolls back the
    whole run (``BEGIN IMMEDIATE`` also serializes concurrent runners).
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    with connect(path) as conn:
        applied = _apply_pending(conn)
        version = _read_version(conn)
    return {"schema_version": version, "applied": applied}


def _apply_pending(conn: sqlite3.Connection) -> list[int]:
    """Apply every pending migration inside one ``BEGIN IMMEDIATE`` transaction.

    ``BEGIN IMMEDIATE`` takes the write lock first, so concurrent runners
    serialize on it: the busy timeout covers the wait, and a lock that is
    still unavailable afterwards is retried for a bounded time (nothing has
    run yet, so the single-transaction guarantee is untouched). Once the
    first migration step has started, any exception rolls the whole run back
    and is re-raised without a retry.
    """
    retry_while_locked(lambda: conn.execute("BEGIN IMMEDIATE"))
    try:
        current = _ensure_version_row(conn)
        applied: list[int] = []
        for version, step in migrations():
            if version <= current:
                continue
            step(conn)
            conn.execute("UPDATE schema_version SET version = ?", (version,))
            current = version
            applied.append(version)
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise
    return applied


def _ensure_version_row(conn: sqlite3.Connection) -> int:
    """Create ``schema_version`` if absent and return the current version (0 if new)."""
    conn.execute(SCHEMA_VERSION_DDL)
    version = _read_version(conn)
    if version is None:
        conn.execute("INSERT INTO schema_version (version) VALUES (0)")
        return 0
    return version


def _read_version(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    return None if row is None else int(row["version"])


def _rollback(conn: sqlite3.Connection) -> None:
    """Roll back, never masking the exception in flight."""
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass
