"""Tests for m0002: read-only, defensive, idempotent backfill of the loose files."""

from __future__ import annotations

import json
import os

from shared import SqliteStore, migrate
from shared.migrations import m0002_backfill

GOOD_RUN = {
    "started_at": 1699990000,
    "stopped_at": 1699990500,
    "reason": "idle",
    "llm_cost_usd": 1.25,
    "sessions": [{"id": "ses_1", "title": "T", "cost": 1.25}],
}


def _snapshot(root):
    """path -> (content bytes, mtime_ns) for every file under ``root``."""
    return {
        str(path): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _write_old_files(loose, *, started_at="1700000000\n") -> None:
    (loose.state / "opencode_password").write_text("s3cret\n")
    if started_at is not None:
        (loose.state / "started_at").write_text(started_at)
    (loose.state / "connect-pin").write_text("1700000090")
    (loose.state / "gh_token").write_text("ghs_old\n")
    (loose.state / "metrics.jsonl").write_text(
        "\n".join(
            [
                json.dumps(GOOD_RUN),
                "",
                "   ",
                "not json",
                json.dumps({"started_at": "bad", "stopped_at": 1}),
                json.dumps({"started_at": 1}),  # no stopped_at
                "[1, 2]",  # not an object
                json.dumps({"started_at": 5, "stopped_at": 6, "reason": "max_uptime"}),
            ]
        )
        + "\n"
    )
    (loose.summaries / "ses_abc.md").write_text("# Summary A\n")
    (loose.summaries / "ses_def.md").write_text("# Summary B\n")
    (loose.summaries / "notes.txt").write_text("ignored\n")
    (loose.summaries / "nested").mkdir()
    (loose.summaries / "nested" / "ses_ghi.md").write_text("not a direct child\n")


def _backfill_again(db_path):
    """Run the m0002 function directly against an already migrated DB."""
    from shared.db import connect

    with connect(db_path) as conn:
        m0002_backfill.migrate(conn)


# --- happy path ------------------------------------------------------------


def test_backfill_reads_every_source_and_leaves_files_untouched(loose):
    _write_old_files(loose)
    before = _snapshot(loose.state) | _snapshot(loose.summaries)
    before.pop(str(loose.db), None)

    assert migrate(loose.db) == {"schema_version": 2, "applied": [1, 2]}
    store = SqliteStore(loose.db)

    assert store.get_state("opencode_password") == "s3cret"
    assert store.get_state("started_at") == "1700000000"
    assert store.get_pin() == {"expiry": 1700000090.0, "boot_id": "1700000000"}

    runs = store.list_runs()
    assert [run["reason"] for run in runs] == ["idle", "max_uptime"]
    assert runs[0]["started_at"] == 1699990000.0
    assert runs[0]["llm_cost_usd"] == 1.25
    assert runs[0]["total_cost_usd"] == 1.25
    assert json.loads(runs[0]["sessions_json"]) == GOOD_RUN["sessions"]
    assert runs[1]["sessions_json"] == "[]"

    assert store.get_summary("ses_abc") == "# Summary A\n"
    assert store.get_summary("ses_def") == "# Summary B\n"
    assert store.get_summary("notes") is None
    assert store.get_summary("ses_ghi") is None  # only direct children of the dir

    after = _snapshot(loose.state) | _snapshot(loose.summaries)
    after.pop(str(loose.db), None)
    assert after == before
    assert set(os.listdir(loose.state)) >= {"opencode_password", "started_at", "connect-pin", "gh_token", "metrics.jsonl"}


def test_gh_token_is_never_backfilled(loose):
    _write_old_files(loose)
    migrate(loose.db)
    store = SqliteStore(loose.db)
    assert store.get_state("gh_token") is None
    assert store.get_token("anything/repo") is None


def test_backfill_is_idempotent(loose):
    _write_old_files(loose)
    migrate(loose.db)
    store = SqliteStore(loose.db)
    counts = (len(store.list_runs()), len(store.list_work_items()))
    _backfill_again(loose.db)
    _backfill_again(loose.db)
    assert (len(store.list_runs()), len(store.list_work_items())) == counts
    assert len(store.list_runs()) == 2  # metric_runs has no natural key: deduped by (start, stop)


def test_backfill_does_not_overwrite_newer_rows(loose):
    _write_old_files(loose)
    migrate(loose.db)
    store = SqliteStore(loose.db)
    store.set_state("opencode_password", "new-password")
    store.put_summary("ses_abc", "rewritten by the agent")
    _backfill_again(loose.db)
    assert store.get_state("opencode_password") == "new-password"
    assert store.get_summary("ses_abc") == "rewritten by the agent"


# --- defensive behaviour ---------------------------------------------------


def test_missing_files_are_not_an_error(loose):
    assert migrate(loose.db) == {"schema_version": 2, "applied": [1, 2]}
    store = SqliteStore(loose.db)
    assert store.get_pin() is None
    assert store.list_runs() == []
    assert store.get_state("opencode_password") is None


def test_pin_without_started_at_is_skipped(loose):
    _write_old_files(loose, started_at=None)
    migrate(loose.db)
    assert SqliteStore(loose.db).get_pin() is None


def test_unparseable_pin_is_skipped(loose):
    _write_old_files(loose)
    (loose.state / "connect-pin").write_text("garbage")
    migrate(loose.db)
    assert SqliteStore(loose.db).get_pin() is None


def test_empty_and_non_utf8_files_are_skipped(loose):
    (loose.state / "opencode_password").write_text("")
    (loose.state / "started_at").write_bytes(b"\xff\xfe\x00bad")
    (loose.summaries / "ses_bad.md").write_bytes(b"\xff\xfe")
    (loose.summaries / "ses_ok.md").write_text("fine")
    migrate(loose.db)
    store = SqliteStore(loose.db)
    assert store.get_state("opencode_password") is None
    assert store.get_state("started_at") is None
    assert store.get_summary("ses_bad") is None
    assert store.get_summary("ses_ok") == "fine"
