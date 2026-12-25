"""Migration 2: read-only, defensive backfill from the retired loose files.

Sources (each optional; none is ever modified, renamed or deleted):

- ``$VM_STATE_DIR/metrics.jsonl`` → ``metric_runs`` (blank and malformed
  lines are skipped, like ``vibectl metrics`` does today)
- ``$VM_SUMMARIES_DIR/*.md`` → ``summaries`` keyed by the filename stem
- ``$VM_STATE_DIR/opencode_password`` and ``started_at`` → ``state``
- ``$VM_STATE_DIR/connect-pin`` → the ``connect_pin`` state row, its
  ``boot_id`` derived from ``started_at`` (the boot that wrote the pin)

``gh_token`` is deliberately **not** backfilled (plan decision 3): the file
carries no repo name, and the first ``start-work`` mints a fresh
repo-scoped token. Every insert is idempotent, so re-running the migration
never duplicates or overwrites newer data.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from ..migrate import add_migration
from ..schema import default_state_dir, default_summaries_dir

STATE_FILES = ("opencode_password", "started_at")
METRICS_FILE = "metrics.jsonl"
PIN_FILE = "connect-pin"
PIN_KEY = "connect_pin"


def migrate(conn: sqlite3.Connection) -> None:
    """Backfill whatever loose files exist; missing ones are not an error."""
    state_dir = default_state_dir()
    _backfill_state(conn, state_dir)
    _backfill_pin(conn, state_dir)
    _backfill_metrics(conn, state_dir / METRICS_FILE)
    _backfill_summaries(conn, default_summaries_dir())


# --- helpers ---------------------------------------------------------------


def _read_text(path: Path) -> str | None:
    """Stripped file content, or ``None`` when absent, empty or unreadable."""
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _mtime(path: Path) -> float:
    """The file's mtime (kept as the row timestamp), or now if unavailable."""
    try:
        return path.stat().st_mtime
    except OSError:
        return time.time()


def _as_float(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _insert_state(
    conn: sqlite3.Connection, key: str, value: str, *, boot_id: str | None, updated_at: float
) -> None:
    """Add a state row unless the key already exists."""
    conn.execute(
        "INSERT OR IGNORE INTO state (key, value, boot_id, updated_at) VALUES (?, ?, ?, ?)",
        (key, value, boot_id, updated_at),
    )


# --- state rows and connect pin -------------------------------------------


def _backfill_state(conn: sqlite3.Connection, state_dir: Path) -> None:
    for name in STATE_FILES:
        path = state_dir / name
        value = _read_text(path)
        if value is not None:
            _insert_state(conn, name, value, boot_id=None, updated_at=_mtime(path))


def _backfill_pin(conn: sqlite3.Connection, state_dir: Path) -> None:
    """Pin row with ``boot_id`` = the ``started_at`` of the boot that wrote it."""
    expiry = _as_float(_read_text(state_dir / PIN_FILE))
    started = _as_float(_read_text(state_dir / "started_at"))
    if expiry is None or started is None:
        return  # no pin, or its boot cannot be derived
    boot_id = str(int(started))
    _insert_state(
        conn, PIN_KEY, str(expiry), boot_id=boot_id, updated_at=_mtime(state_dir / PIN_FILE)
    )


# --- metrics.jsonl ---------------------------------------------------------


def _parse_run(line: str) -> dict | None:
    """One ``metrics.jsonl`` line → a ``metric_runs`` row; ``None`` if malformed.

    The old format has only ``llm_cost_usd``; it was the total OpenCode cost
    of the run, so ``total_cost_usd`` is set to the same value.
    """
    line = line.strip()
    if not line:
        return None
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None
    started = _as_float(record.get("started_at"))
    stopped = _as_float(record.get("stopped_at"))
    if started is None or stopped is None:
        return None
    cost = _as_float(record.get("llm_cost_usd")) or 0.0
    sessions = record.get("sessions")
    return {
        "started_at": started,
        "stopped_at": stopped,
        "reason": str(record.get("reason", "")),
        "llm_cost_usd": cost,
        "total_cost_usd": cost,
        "sessions_json": json.dumps(sessions if isinstance(sessions, list) else []),
    }


def _run_exists(conn: sqlite3.Connection, started_at: float, stopped_at: float) -> bool:
    row = conn.execute(
        "SELECT 1 FROM metric_runs WHERE started_at = ? AND stopped_at = ?",
        (started_at, stopped_at),
    ).fetchone()
    return row is not None


def _backfill_metrics(conn: sqlite3.Connection, path: Path) -> None:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        run = _parse_run(line)
        if run is None or _run_exists(conn, run["started_at"], run["stopped_at"]):
            continue
        conn.execute(
            "INSERT INTO metric_runs"
            " (started_at, stopped_at, reason, llm_cost_usd, total_cost_usd, sessions_json)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            tuple(run.values()),
        )


# --- summaries/*.md --------------------------------------------------------


def _backfill_summaries(conn: sqlite3.Connection, summaries_dir: Path) -> None:
    if not summaries_dir.is_dir():
        return
    for path in sorted(summaries_dir.glob("*.md")):
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue  # left untouched on disk; nothing sensible to store
        conn.execute(
            "INSERT OR IGNORE INTO summaries (session_id, content, updated_at) VALUES (?, ?, ?)",
            (path.stem, content, _mtime(path)),
        )


add_migration(version=2, migrate=migrate)
