"""Low-level SQLite access shared by SqliteStore and the migration runner."""

from __future__ import annotations

import contextlib
import os
import random
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path

DIR_MODE = 0o700
FILE_MODE = 0o600
# Generous cap on how long a statement waits for a lock held by another
# connection (the watcher, a concurrent ``fly machine exec`` call, a boot
# migration). A cap, not a delay: the wait ends as soon as the lock frees.
BUSY_TIMEOUT_S = 30.0
# A few lock waits bypass the busy timeout and fail at once (see
# ``retry_while_locked``); those are retried this many times, with jitter so
# simultaneous waiters spread out. ~1 s of waiting in total.
LOCK_RETRIES = 50
LOCK_SLEEP_S = 0.02


def is_locked(exc: sqlite3.OperationalError) -> bool:
    """Whether ``exc`` is SQLite's ``SQLITE_BUSY`` family ("database is locked")."""
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _lock_sleep() -> None:
    time.sleep(LOCK_SLEEP_S * random.uniform(0.5, 1.5))


def retry_while_locked(statement: Callable[[], object]) -> None:
    """Run ``statement``; while it fails with "database is locked", retry briefly.

    SQLite does not consult the busy timeout for every lock wait — changing
    the journal mode is one such path — and reports ``database is locked``
    at once. This supplies the wait. The last error is re-raised if the lock
    never frees; any other exception propagates immediately.
    """
    for attempt in range(1, LOCK_RETRIES + 1):
        try:
            statement()
            return
        except sqlite3.OperationalError as exc:
            if not is_locked(exc) or attempt == LOCK_RETRIES:
                raise
            _lock_sleep()


@contextlib.contextmanager
def connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    """Open ``db_path`` (created if absent) as one short-lived connection.

    Directory 0700 and file 0600 are (re)applied on every open. WAL mode and
    ``PRAGMA foreign_keys=ON`` are set per connection; the connection is in
    autocommit mode (``isolation_level=None``) so callers manage
    ``BEGIN``/``COMMIT`` explicitly and nothing is left uncommitted.
    """
    path = Path(db_path)
    path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    os.chmod(path.parent, DIR_MODE)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S, isolation_level=None)
    try:
        # chmod before WAL creates its -wal/-shm side files so they inherit 0600
        os.chmod(path, FILE_MODE)
        conn.row_factory = sqlite3.Row
        # Concurrent runners opening the same fresh DB race on this pragma:
        # the switch to WAL needs an exclusive lock, reported as "locked"
        # without waiting on the busy timeout.
        retry_while_locked(lambda: conn.execute("PRAGMA journal_mode=WAL"))
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
    finally:
        conn.close()
