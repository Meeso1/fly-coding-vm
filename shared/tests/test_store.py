"""Tests for SqliteStore: every interface method, shapes and failure modes."""

from __future__ import annotations

import contextlib
import importlib
import sqlite3

import pytest

from shared import CURRENT_SCHEMA_VERSION, StateStore, SqliteStore

db_module = importlib.import_module("shared.db")


def test_state_store_is_abstract():
    with pytest.raises(TypeError):
        StateStore()  # type: ignore[abstract]


def test_db_path_defaults_to_env_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("VM_STATE_DIR", str(tmp_path / "vmstate"))
    assert SqliteStore().db_path == tmp_path / "vmstate" / "state.db"
    assert SqliteStore(tmp_path / "elsewhere.db").db_path == tmp_path / "elsewhere.db"


# --- single values, pin, tokens --------------------------------------------


def test_state_roundtrip_and_missing(store):
    assert store.set_state("opencode_password", "pw", boot_id="b1") == {}
    assert store.get_state("opencode_password") == "pw"
    assert store.get_state("missing") is None


def test_set_state_upserts(store):
    store.set_state("started_at", "1")
    store.set_state("started_at", "2", boot_id="boot-2")
    assert store.get_state("started_at") == "2"


def test_pin_roundtrip_and_missing(store):
    assert store.get_pin() is None
    assert store.set_pin(1700.5, "boot-1") == {}
    assert store.get_pin() == {"expiry": 1700.5, "boot_id": "boot-1"}
    store.set_state("connect_pin", "not a float")
    assert store.get_pin() is None


def test_token_roundtrip_and_missing(store):
    assert store.get_token("o/r") is None
    assert store.set_token("o/r", "ghs_1", 2000.0) == {}
    assert store.get_token("o/r") == {"token": "ghs_1", "expires_at": 2000.0}
    store.set_token("o/r", "ghs_2", 3000.0)  # upsert, repo is the key
    assert store.get_token("o/r") == {"token": "ghs_2", "expires_at": 3000.0}


# --- work items and links -------------------------------------------------


def test_work_item_lifecycle(store):
    row = store.create_work_item(
        "w1", "do the thing", "o/r", "main", source="cli", starter_session_id=None
    )
    assert row["id"] == "w1"
    assert row["prompt"] == "do the thing"
    assert row["status"] == "pending"
    assert row["source"] == "cli"
    assert row["starter_session_id"] is None
    assert set(row) == {
        "id",
        "prompt",
        "repo",
        "branch",
        "status",
        "source",
        "starter_session_id",
        "created_at",
        "updated_at",
    }
    assert store.get_work_item("w1") == row
    assert store.get_work_item("nope") is None

    assert store.set_status("w1", "succeeded")["status"] == "succeeded"
    assert store.list_work_items() == [store.get_work_item("w1")]
    store.create_work_item("w2", "second", "o/r", None, source="session", starter_session_id="ses_0")
    assert [row["id"] for row in store.list_work_items()] == ["w1", "w2"]


def test_set_status_unknown_work_item_raises(store):
    with pytest.raises(KeyError, match="nope"):
        store.set_status("nope", "succeeded")


def test_link_session_is_idempotent_and_requires_work_item(store):
    store.create_work_item("w1", "p", "o/r", None, source="cli", starter_session_id=None)
    assert store.link_session("w1", "ses_1", "worker") == {}
    assert store.link_session("w1", "ses_1", "worker") == {}  # second link ignored
    assert store.link_session("w1", "ses_1", "starter") == {}  # different role = new row
    link = store.links_for("ses_1")[0]
    assert set(link) == {"work_item_id", "session_id", "role", "created_at"}
    assert (link["work_item_id"], link["session_id"]) == ("w1", "ses_1")
    assert [l["role"] for l in store.links_for("ses_1")] == ["worker", "starter"]
    assert store.links_for("not-linked") == []
    with pytest.raises(KeyError, match="nope"):
        store.link_session("nope", "ses_1", "worker")


# --- failures --------------------------------------------------------------


def test_add_and_list_failures(store):
    store.create_work_item("w1", "p", "o/r", None, source="cli", starter_session_id=None)
    store.create_work_item("w2", "p2", "o/r", None, source="cli", starter_session_id=None)
    f1 = store.add_failure("w1", "could not push")
    f2 = store.add_failure("w2", "no network")
    assert f1 == {
        "id": f1["id"],
        "work_item_id": "w1",
        "description": "could not push",
        "created_at": f1["created_at"],
    }
    assert store.list_failures() == [f1, f2]
    assert store.list_failures("w1") == [f1]
    assert store.list_failures("no-work-item") == []
    with pytest.raises(KeyError, match="nope"):
        store.add_failure("nope", "x")


# --- runs and summaries -----------------------------------------------------


def test_add_and_list_runs(store):
    assert store.add_run(1.0, 2.0, "idle", 1.5, 1.5, "[]") == {"id": 1}
    assert store.add_run(3.0, 4.0, "max_uptime", 0.0, 0.0, '[{"id": "s1"}]') == {"id": 2}
    runs = store.list_runs()
    assert [run["id"] for run in runs] == [1, 2]
    assert runs[0]["started_at"] == 1.0
    assert runs[0]["stopped_at"] == 2.0
    assert runs[0]["reason"] == "idle"
    assert runs[0]["llm_cost_usd"] == 1.5
    assert runs[0]["total_cost_usd"] == 1.5
    assert runs[0]["sessions_json"] == "[]"


def test_summary_roundtrip(store):
    assert store.get_summary("ses_9") is None
    assert store.put_summary("ses_9", "# summary\n") == {}
    assert store.get_summary("ses_9") == "# summary\n"
    store.put_summary("ses_9", "rewritten")
    assert store.get_summary("ses_9") == "rewritten"


def test_schema_version(store, tmp_path):
    assert store.schema_version() == CURRENT_SCHEMA_VERSION == 2
    assert SqliteStore(tmp_path / "fresh.db").schema_version() == 0


# --- storage settings -------------------------------------------------------


def test_one_connection_per_operation_keeps_wal_and_private_perms(db_path, monkeypatch):
    opened = []
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        opened.append(kwargs.get("database", args[0] if args else None))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("shared.db.sqlite3.connect", counting_connect)
    store = SqliteStore(db_path)
    store.set_state("k", "v")
    store.get_state("k")
    store.list_work_items()
    assert len(opened) == 3  # nothing is held across operations

    assert db_path.stat().st_mode & 0o777 == 0o600
    assert db_path.parent.stat().st_mode & 0o777 == 0o700
    with db_module.connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1