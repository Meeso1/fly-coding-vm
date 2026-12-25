"""Contract parity: SqliteStore and a plain in-memory StateStore agree.

``ExecStore`` (vibectl) satisfies the same interface remotely; a second
local implementation exercising it here catches any SQL-specific shape the
interface accidentally leaks (missing keys, extra keys, wrong types).
"""

from __future__ import annotations

import time
import uuid

from shared import CURRENT_SCHEMA_VERSION, SqliteStore, StateStore


class DictStore(StateStore):
    """Minimal in-memory StateStore: the reference reading of the interface."""

    def __init__(self) -> None:
        self.state: dict[str, dict] = {}
        self.tokens: dict[str, dict] = {}
        self.work_items: dict[str, dict] = {}
        self.links: dict[tuple[str, str, str], dict] = {}
        self.failures: list[dict] = []
        self.runs: list[dict] = []
        self.summaries: dict[str, str] = {}

    def get_state(self, key: str) -> str | None:
        return self.state.get(key, {}).get("value")

    def set_state(self, key: str, value: str, boot_id: str | None = None) -> dict:
        self.state[key] = {"value": value, "boot_id": boot_id, "updated_at": time.time()}
        return {}

    def get_pin(self) -> dict | None:
        row = self.state.get("connect_pin")
        if row is None or row["value"] is None:
            return None
        return {"expiry": float(row["value"]), "boot_id": row["boot_id"] or ""}

    def set_pin(self, expiry: float, boot_id: str) -> dict:
        return self.set_state("connect_pin", str(float(expiry)), boot_id)

    def get_token(self, repo: str) -> dict | None:
        row = self.tokens.get(repo)
        return None if row is None else {"token": row["token"], "expires_at": row["expires_at"]}

    def set_token(self, repo: str, token: str, expires_at: float) -> dict:
        self.tokens[repo] = {"token": token, "expires_at": expires_at, "updated_at": time.time()}
        return {}

    def create_work_item(
        self, id: str, prompt: str, repo: str, branch: str | None, source: str, starter_session_id: str | None
    ) -> dict:
        now = time.time()
        self.work_items[id] = {
            "id": id,
            "prompt": prompt,
            "repo": repo,
            "branch": branch,
            "status": "pending",
            "source": source,
            "starter_session_id": starter_session_id,
            "created_at": now,
            "updated_at": now,
        }
        return dict(self.work_items[id])

    def get_work_item(self, id: str) -> dict | None:
        row = self.work_items.get(id)
        return None if row is None else dict(row)

    def set_status(self, id: str, status: str) -> dict:
        row = self._require(id)
        row["status"] = status
        row["updated_at"] = time.time()
        return dict(row)

    def list_work_items(self) -> list[dict]:
        return [dict(row) for row in self.work_items.values()]

    def link_session(self, id: str, sid: str, role: str) -> dict:
        self._require(id)
        self.links.setdefault(
            (id, sid, role), {"work_item_id": id, "session_id": sid, "role": role, "created_at": time.time()}
        )
        return {}

    def links_for(self, sid: str) -> list[dict]:
        return [dict(link) for link in self.links.values() if link["session_id"] == sid]

    def add_failure(self, id: str, description: str) -> dict:
        self._require(id)
        # Like SqliteStore: a store-generated opaque id (UUIDv4), not derived from the row.
        row = {"id": str(uuid.uuid4()), "work_item_id": id, "description": description, "created_at": time.time()}
        self.failures.append(row)
        return dict(row)

    def list_failures(self, id: str | None = None) -> list[dict]:
        return [dict(row) for row in self.failures if id is None or row["work_item_id"] == id]

    def add_run(
        self, started_at: float, stopped_at: float, reason: str, llm_cost_usd: float, total_cost_usd: float, sessions_json: str
    ) -> dict:
        self.runs.append(
            {
                "id": len(self.runs) + 1,
                "started_at": started_at,
                "stopped_at": stopped_at,
                "reason": reason,
                "llm_cost_usd": llm_cost_usd,
                "total_cost_usd": total_cost_usd,
                "sessions_json": sessions_json,
            }
        )
        return {"id": self.runs[-1]["id"]}

    def list_runs(self) -> list[dict]:
        return [dict(row) for row in self.runs]

    def put_summary(self, sid: str, content: str) -> dict:
        self.summaries[sid] = content
        return {}

    def get_summary(self, sid: str) -> str | None:
        return self.summaries.get(sid)

    def schema_version(self) -> int:
        return CURRENT_SCHEMA_VERSION

    def _require(self, id: str) -> dict:
        row = self.work_items.get(id)
        if row is None:
            raise KeyError(f"unknown work item: {id}")
        return row


CALLS: list[tuple[str, tuple]] = [
    ("schema_version", ()),
    ("set_state", ("opencode_password", "pw")),
    ("set_state", ("opencode_password", "pw2", "boot-1")),
    ("get_state", ("opencode_password",)),
    ("get_state", ("missing",)),
    ("set_pin", (1234.5, "boot-1")),
    ("get_pin", ()),
    ("set_token", ("o/r", "ghs_1", 999.0)),
    ("get_token", ("o/r",)),
    ("get_token", ("o/none",)),
    ("create_work_item", ("w1", "prompt", "o/r", "main", "session", "ses_starter")),
    ("get_work_item", ("w1",)),
    ("get_work_item", ("missing",)),
    ("set_status", ("w1", "succeeded")),
    ("list_work_items", ()),
    ("link_session", ("w1", "ses_worker", "worker")),
    ("link_session", ("w1", "ses_worker", "worker")),
    ("link_session", ("w1", "ses_worker", "starter")),
    ("links_for", ("ses_worker",)),
    ("links_for", ("ses_none",)),
    ("add_failure", ("w1", "could not push")),
    ("list_failures", ()),
    ("list_failures", ("w1",)),
    ("list_failures", ("nope",)),
    ("add_run", (1.0, 2.0, "idle", 1.5, 1.5, "[]")),
    ("list_runs", ()),
    ("put_summary", ("ses_worker", "# summary")),
    ("put_summary", ("ses_worker", "rewritten")),
    ("get_summary", ("ses_worker",)),
    ("get_summary", ("ses_none",)),
]


def _without_generated_id(row: dict) -> dict:
    """A failure row minus its ``id``: a store-generated opaque string (UUIDv4 in
    SqliteStore), so only its presence and type are part of the contract."""
    assert isinstance(row["id"], str) and row["id"], row
    return {key: value for key, value in row.items() if key != "id"}


def _normalize(name: str, result):
    """Drop what the interface leaves to the store: generated failure ids."""
    if name == "add_failure":
        return _without_generated_id(result)
    if name == "list_failures":
        return [_without_generated_id(row) for row in result]
    return result


def test_stores_agree_on_the_contract(db_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1234.5)
    sqlite_store = SqliteStore(db_path)
    dict_store = DictStore()

    for name, args in CALLS:
        expected = getattr(dict_store, name)(*args)
        actual = getattr(sqlite_store, name)(*args)
        if name == "add_failure":
            # The generated id is opaque but stable: list_failures must return
            # the rows with the ids add_failure handed out.
            work_item = args[0]
            assert [row["id"] for row in sqlite_store.list_failures(work_item)] == [actual["id"]]
            assert [row["id"] for row in dict_store.list_failures(work_item)] == [expected["id"]]
        assert _normalize(name, actual) == _normalize(name, expected), (
            f"{name}{args!r}: {actual!r} != {expected!r}"
        )

    for name, args in (("set_status", ("missing", "succeeded")), ("link_session", ("missing", "s", "worker"))):
        for store in (sqlite_store, dict_store):
            try:
                getattr(store, name)(*args)
            except KeyError:
                pass
            else:  # pragma: no cover - both must raise
                raise AssertionError(f"{store.__class__.__name__}.{name}{args!r} should have raised")