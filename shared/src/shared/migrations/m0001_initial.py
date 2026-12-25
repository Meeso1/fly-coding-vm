"""Migration 1: the initial schema (plan §4).

One ``conn.execute`` per statement — ``executescript`` would implicitly
commit the runner's transaction.
"""

from __future__ import annotations

import sqlite3

from ..migrate import SCHEMA_VERSION_DDL, add_migration

TABLES: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS state ("
    " key TEXT PRIMARY KEY,"
    " value TEXT,"
    " boot_id TEXT,"
    " updated_at REAL"
    ")",
    "CREATE TABLE IF NOT EXISTS tokens ("
    " repo TEXT PRIMARY KEY,"
    " token TEXT,"
    " expires_at REAL,"
    " updated_at REAL"
    ")",
    "CREATE TABLE IF NOT EXISTS work_items ("
    " id TEXT PRIMARY KEY,"
    " prompt TEXT,"
    " repo TEXT,"
    " branch TEXT,"
    " status TEXT,"
    " source TEXT,"
    " starter_session_id TEXT,"
    " created_at REAL,"
    " updated_at REAL"
    ")",
    "CREATE TABLE IF NOT EXISTS work_item_sessions ("
    " work_item_id TEXT,"
    " session_id TEXT,"
    " role TEXT,"
    " created_at REAL,"
    " PRIMARY KEY (work_item_id, session_id, role)"
    ")",
    "CREATE TABLE IF NOT EXISTS failures ("
    " id TEXT PRIMARY KEY,"
    " work_item_id TEXT,"
    " description TEXT,"
    " created_at REAL"
    ")",
    "CREATE TABLE IF NOT EXISTS metric_runs ("
    " id INTEGER PRIMARY KEY,"
    " started_at REAL,"
    " stopped_at REAL,"
    " reason TEXT,"
    " llm_cost_usd REAL,"
    " total_cost_usd REAL,"
    " sessions_json TEXT"
    ")",
    "CREATE TABLE IF NOT EXISTS summaries ("
    " session_id TEXT PRIMARY KEY,"
    " content TEXT,"
    " updated_at REAL"
    ")",
)


def migrate(conn: sqlite3.Connection) -> None:
    """Create every table from plan §4."""
    conn.execute(SCHEMA_VERSION_DDL)
    for ddl in TABLES:
        conn.execute(ddl)


add_migration(version=1, migrate=migrate)
