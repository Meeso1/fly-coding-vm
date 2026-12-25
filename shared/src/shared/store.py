"""``SqliteStore``: the ``StateStore`` over one SQLite file on the VM.

One connection per operation (WAL, foreign keys on, 0700/0600). The schema
must already be migrated — ``shared.migrate()`` runs at VM boot; the store
never migrates itself. No ORM: plain SQL with ``sqlite3.Row`` results.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from pathlib import Path

from .db import connect
from .interface import StateStore
from .schema import default_db_path

PIN_KEY = "connect_pin"


def _now() -> float:
    return time.time()


def _as_float(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _rows(cursor: sqlite3.Cursor) -> list[dict]:
    return [dict(row) for row in cursor.fetchall()]


def _fetch_work_item(conn: sqlite3.Connection, id: str) -> dict | None:
    row = conn.execute("SELECT * FROM work_items WHERE id = ?", (id,)).fetchone()
    return dict(row) if row is not None else None


def _require_work_item(conn: sqlite3.Connection, id: str) -> None:
    if _fetch_work_item(conn, id) is None:
        raise KeyError(f"unknown work item: {id}")


class SqliteStore(StateStore):
    """``StateStore`` backed by ``$VM_STATE_DIR/state.db`` (default ``/data/state``)."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()

    # --- single values, connect pin, tokens ---------------------------------

    def get_state(self, key: str) -> str | None:
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else None

    def set_state(self, key: str, value: str, boot_id: str | None = None) -> dict:
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO state (key, value, boot_id, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " boot_id = excluded.boot_id, updated_at = excluded.updated_at",
                (key, value, boot_id, _now()),
            )
        return {}

    def get_pin(self) -> dict | None:
        with connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value, boot_id FROM state WHERE key = ?", (PIN_KEY,)
            ).fetchone()
        expiry = _as_float(row["value"]) if row is not None else None
        if expiry is None:
            return None
        return {"expiry": expiry, "boot_id": row["boot_id"] or ""}

    def set_pin(self, expiry: float, boot_id: str) -> dict:
        return self.set_state(PIN_KEY, str(float(expiry)), boot_id)

    def get_token(self, repo: str) -> dict | None:
        with connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT token, expires_at FROM tokens WHERE repo = ?", (repo,)
            ).fetchone()
        if row is None:
            return None
        return {"token": row["token"], "expires_at": row["expires_at"]}

    def set_token(self, repo: str, token: str, expires_at: float) -> dict:
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO tokens (repo, token, expires_at, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(repo) DO UPDATE SET token = excluded.token,"
                " expires_at = excluded.expires_at, updated_at = excluded.updated_at",
                (repo, token, expires_at, _now()),
            )
        return {}

    # --- work items and session links ---------------------------------------

    def create_work_item(
        self,
        id: str,
        prompt: str,
        repo: str,
        branch: str | None,
        source: str,
        starter_session_id: str | None,
    ) -> dict:
        now = _now()
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO work_items (id, prompt, repo, branch, status, source,"
                " starter_session_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (id, prompt, repo, branch, "pending", source, starter_session_id, now, now),
            )
            return _fetch_work_item(conn, id) or {}

    def get_work_item(self, id: str) -> dict | None:
        with connect(self.db_path) as conn:
            return _fetch_work_item(conn, id)

    def set_status(self, id: str, status: str) -> dict:
        with connect(self.db_path) as conn:
            _require_work_item(conn, id)
            conn.execute(
                "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now(), id),
            )
            return _fetch_work_item(conn, id) or {}

    def list_work_items(self) -> list[dict]:
        with connect(self.db_path) as conn:
            return _rows(
                conn.execute("SELECT * FROM work_items ORDER BY created_at, id")
            )

    def link_session(self, id: str, sid: str, role: str) -> dict:
        with connect(self.db_path) as conn:
            _require_work_item(conn, id)
            conn.execute(
                "INSERT OR IGNORE INTO work_item_sessions"
                " (work_item_id, session_id, role, created_at) VALUES (?, ?, ?, ?)",
                (id, sid, role, _now()),
            )
        return {}

    def links_for(self, sid: str) -> list[dict]:
        with connect(self.db_path) as conn:
            return _rows(
                conn.execute(
                    "SELECT * FROM work_item_sessions WHERE session_id = ?"
                    " ORDER BY created_at, work_item_id",
                    (sid,),
                )
            )

    # --- failure notes -----------------------------------------------------

    def add_failure(self, id: str, description: str) -> dict:
        now = _now()
        failure_id = str(uuid.uuid4())
        with connect(self.db_path) as conn:
            _require_work_item(conn, id)
            conn.execute(
                "INSERT INTO failures (id, work_item_id, description, created_at)"
                " VALUES (?, ?, ?, ?)",
                (failure_id, id, description, now),
            )
        return {
            "id": failure_id,
            "work_item_id": id,
            "description": description,
            "created_at": now,
        }

    def list_failures(self, id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM failures"
        params: tuple = ()
        if id is not None:
            sql += " WHERE work_item_id = ?"
            params = (id,)
        with connect(self.db_path) as conn:
            return _rows(conn.execute(sql + " ORDER BY created_at, id", params))

    # --- metrics and summaries ---------------------------------------------

    def add_run(
        self,
        started_at: float,
        stopped_at: float,
        reason: str,
        llm_cost_usd: float,
        total_cost_usd: float,
        sessions_json: str,
    ) -> dict:
        with connect(self.db_path) as conn:
            cursor = conn.execute(
                "INSERT INTO metric_runs (started_at, stopped_at, reason, llm_cost_usd,"
                " total_cost_usd, sessions_json) VALUES (?, ?, ?, ?, ?, ?)",
                (started_at, stopped_at, reason, llm_cost_usd, total_cost_usd, sessions_json),
            )
            return {"id": cursor.lastrowid}

    def list_runs(self) -> list[dict]:
        with connect(self.db_path) as conn:
            return _rows(conn.execute("SELECT * FROM metric_runs ORDER BY id"))

    def put_summary(self, sid: str, content: str) -> dict:
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO summaries (session_id, content, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(session_id) DO UPDATE SET content = excluded.content,"
                " updated_at = excluded.updated_at",
                (sid, content, _now()),
            )
        return {}

    def get_summary(self, sid: str) -> str | None:
        with connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT content FROM summaries WHERE session_id = ?", (sid,)
            ).fetchone()
        return row["content"] if row is not None else None

    # --- schema -------------------------------------------------------------

    def schema_version(self) -> int:
        with connect(self.db_path) as conn:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
            ).fetchone()
            if table is None:
                return 0
            row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        return int(row["version"]) if row is not None else 0
