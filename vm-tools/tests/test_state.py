"""Tests for `vm-tools state <METHOD>`: the one-JSON-line contract of every method."""

from __future__ import annotations

import contextlib
import json
import sqlite3

import pytest

from shared import CURRENT_SCHEMA_VERSION, SqliteStore
from vm_tools import cli
from vm_tools.work import WorkResult


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    """A private state dir for the CLI (``$VM_STATE_DIR`` on the VM)."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("VM_STATE_DIR", str(state_dir))
    return state_dir


def call(capsys, *argv) -> tuple[int, dict]:
    """Run ``vm-tools state <argv>``; return (exit code, parsed JSON line)."""
    code = cli.main(["state", *argv])
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1, f"stdout must be exactly one JSON line, got: {out!r}"
    return code, json.loads(lines[0])


def ok(capsys, *argv):
    """A successful call returns (data, exit code 0) with ``ok`` true."""
    code, reply = call(capsys, *argv)
    assert code == 0
    assert reply["ok"] is True
    return reply["data"]


def err(capsys, *argv) -> dict:
    """A failing call returns the ``{"ok": false, "error"}`` envelope and exit 1."""
    code, reply = call(capsys, *argv)
    assert code == 1
    assert reply["ok"] is False
    assert isinstance(reply["error"], str) and reply["error"].strip()
    assert len(reply["error"].splitlines()) == 1  # brief: never multiline
    return reply


def test_migrate_and_schema_version(capsys, state_dir):
    assert ok(capsys, "migrate") == {"schema_version": 2, "applied": [1, 2]}
    assert ok(capsys, "migrate") == {"schema_version": 2, "applied": []}  # idempotent
    assert ok(capsys, "schema-version") == {"version": CURRENT_SCHEMA_VERSION}


def test_state_roundtrip(capsys, state_dir):
    assert ok(capsys, "get-state", "--key", "missing") == {"value": None}
    assert ok(capsys, "set-state", "--key", "opencode_password", "--value", "pw", "--boot-id", "b1") == {}
    assert ok(capsys, "get-state", "--key", "opencode_password") == {"value": "pw"}
    assert ok(capsys, "set-state", "--key", "started_at", "--value", "99") == {}
    assert ok(capsys, "get-state", "--key", "started_at") == {"value": "99"}  # upserted


def test_pin_roundtrip(capsys, state_dir):
    ok(capsys, "migrate")
    assert ok(capsys, "get-pin") is None
    assert ok(capsys, "set-pin", "--expiry", "1700.5", "--boot-id", "boot-1") == {}
    assert ok(capsys, "get-pin") == {"expiry": 1700.5, "boot_id": "boot-1"}


def test_token_roundtrip(capsys, state_dir):
    ok(capsys, "migrate")
    assert ok(capsys, "get-token", "--repo", "o/r") is None
    assert ok(capsys, "set-token", "--repo", "o/r", "--token", "ghs_1", "--expires-at", "2000") == {}
    assert ok(capsys, "get-token", "--repo", "o/r") == {"token": "ghs_1", "expires_at": 2000.0}


def test_work_item_flow(capsys, state_dir, tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Do the thing.\n")
    ok(capsys, "migrate")

    item = ok(
        capsys,
        "create-work-item",
        "--id",
        "w1",
        "--prompt-file",
        str(prompt),
        "--repo",
        "o/r",
        "--branch",
        "main",
        "--starter-sid",
        "ses_starter",
    )
    assert item["id"] == "w1"
    assert item["prompt"] == "Do the thing.\n"
    assert item["status"] == "pending"
    assert item["source"] == "session"  # default
    assert item["starter_session_id"] == "ses_starter"

    assert ok(capsys, "get-work-item", "--id", "w1") == item
    assert ok(capsys, "get-work-item", "--id", "nope") is None

    assert ok(capsys, "set-status", "--work-item", "w1", "--status", "succeeded")["status"] == "succeeded"
    listed = ok(capsys, "list-work-items")
    assert [row["id"] for row in listed] == ["w1"]
    assert listed[0]["status"] == "succeeded"

    assert ok(capsys, "link-session", "--work-item", "w1", "--sid", "ses_worker", "--role", "worker") == {}
    links = ok(capsys, "links-for", "--sid", "ses_worker")
    assert [l["role"] for l in links] == ["worker"]
    assert links[0]["work_item_id"] == "w1"
    assert ok(capsys, "links-for", "--sid", "not_linked") == []

    failure = ok(capsys, "add-failure", "--work-item", "w1", "--text", "could not push")
    assert failure["work_item_id"] == "w1"
    assert failure["description"] == "could not push"
    note = tmp_path / "note.txt"
    note.write_text("long note\n")
    failure2 = ok(capsys, "add-failure", "--work-item", "w1", "--file", str(note))
    assert failure2["description"] == "long note\n"
    assert len(ok(capsys, "list-failures", "--work-item", "w1")) == 2
    assert ok(capsys, "list-failures") == ok(capsys, "list-failures", "--work-item", "w1")
    assert ok(capsys, "list-failures", "--work-item", "other") == []


def test_set_status_only_accepts_succeeded(capsys, state_dir):
    ok(capsys, "migrate")
    prompt = state_dir.parent / "p.md"
    prompt.write_text("x")
    ok(capsys, "create-work-item", "--id", "w1", "--prompt-file", str(prompt), "--repo", "o/r")
    for status in ("failed", "pending", "running", "SUCCESS", ""):
        reply = err(capsys, "set-status", "--work-item", "w1", "--status", status)
        assert "succeeded" in reply["error"]
    assert ok(capsys, "get-work-item", "--id", "w1")["status"] == "pending"  # unchanged


def test_add_run_and_list_runs(capsys, state_dir, tmp_path):
    ok(capsys, "migrate")
    sessions = tmp_path / "sessions.json"
    sessions.write_text('[{"id": "s1", "cost": 1.5}]')
    data = ok(
        capsys,
        "add-run",
        "--started-at",
        "100",
        "--stopped-at",
        "200",
        "--reason",
        "idle",
        "--llm-cost",
        "1.5",
        "--total-cost",
        "1.5",
        "--sessions-json-file",
        str(sessions),
    )
    assert data == {"id": 1}
    runs = ok(capsys, "list-runs")
    assert len(runs) == 1
    assert runs[0]["sessions_json"] == '[{"id": "s1", "cost": 1.5}]'


def test_summary_roundtrip(capsys, state_dir, tmp_path):
    ok(capsys, "migrate")
    assert ok(capsys, "get-summary", "--sid", "ses_1") is None
    summary = tmp_path / "summary.md"
    summary.write_text("# Summary\n")
    assert ok(capsys, "put-summary", "--sid", "ses_1", "--file", str(summary)) == {}
    assert ok(capsys, "get-summary", "--sid", "ses_1") == {"content": "# Summary\n"}


def test_cli_and_store_share_the_db(capsys, state_dir):
    ok(capsys, "set-state", "--key", "opencode_password", "--value", "pw")
    assert SqliteStore().get_state("opencode_password") == "pw"


def test_methods_work_on_a_fresh_db_before_boot_migration(capsys, state_dir):
    """No boot migration yet: data methods ensure the schema, still one JSON line."""
    assert ok(capsys, "schema-version") == {"version": 0}  # pure read: raw 0, no migration
    assert SqliteStore().schema_version() == 0  # the read migrated nothing
    assert ok(capsys, "get-state", "--key", "missing") == {"value": None}
    assert SqliteStore().schema_version() == CURRENT_SCHEMA_VERSION  # get-state ensured it
    assert ok(capsys, "set-state", "--key", "opencode_password", "--value", "pw") == {}
    assert ok(capsys, "set-pin", "--expiry", "1700.5", "--boot-id", "boot-1") == {}
    assert ok(capsys, "get-pin") == {"expiry": 1700.5, "boot_id": "boot-1"}


def test_schema_version_is_a_pure_read_on_an_unmigrated_db(capsys, state_dir):
    """``schema-version`` never migrates: an unmigrated DB reports 0, not 2.

    Plan §2: the local side (``ExecStore``) verifies the RAW schema version and
    refuses an unknown/newer one. A lazy migration here would answer 2 for an
    unmigrated VM and silently defeat that refusal.
    """
    assert not (state_dir / "state.db").exists()
    assert ok(capsys, "schema-version") == {"version": 0}
    assert SqliteStore().schema_version() == 0  # still unmigrated
    with contextlib.closing(sqlite3.connect(state_dir / "state.db", isolation_level=None)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert not tables & {"schema_version", "state"}  # the read wrote no schema


def test_migrate_method_is_not_pre_migrated(capsys, state_dir):
    """``migrate`` must report the steps it applies (that is its contract)."""
    assert ok(capsys, "migrate") == {"schema_version": 2, "applied": [1, 2]}


def test_newer_schema_is_never_touched(capsys, state_dir):
    """ExecStore refuses a newer schema; the CLI must not try to "fix" it."""
    ok(capsys, "migrate")
    with contextlib.closing(sqlite3.connect(state_dir / "state.db", isolation_level=None)) as conn:
        conn.execute("UPDATE schema_version SET version = 99")
    assert ok(capsys, "schema-version") == {"version": 99}
    assert ok(capsys, "get-state", "--key", "opencode_password") == {"value": None}
    assert SqliteStore().schema_version() == 99


def test_errors_are_all_json(capsys, state_dir):
    ok(capsys, "migrate")
    reply = err(capsys, "not-a-method")
    assert "invalid choice" in reply["error"]

    reply = err(capsys, "get-state")
    assert reply["error"] == "the following arguments are required: --key"

    reply = err(capsys, "set-status", "--work-item", "nope", "--status", "succeeded")
    assert reply["error"] == "unknown work item: nope"

    reply = err(capsys, "get-work-item", "--id", "nope", "--not-a-flag")
    assert reply["error"] == "unrecognized arguments"  # values never echoed

    reply = err(capsys, "create-work-item", "--id", "w", "--prompt-file", "/no/such/file", "--repo", "o/r")
    assert "No such file or directory" in reply["error"]

    reply = err(capsys)  # no method at all
    assert "METHOD" in reply["error"]

    prompt = state_dir.parent / "p.md"
    prompt.write_text("x")
    ok(capsys, "create-work-item", "--id", "w1", "--prompt-file", str(prompt), "--repo", "o/r")
    assert "one of --text or --file" in err(capsys, "add-failure", "--work-item", "w1")["error"]
    assert "one of --text or --file" in err(
        capsys, "add-failure", "--work-item", "w1", "--text", "a", "--file", "b"
    )["error"]


def test_help_lists_every_method(capsys, state_dir):
    with pytest.raises(SystemExit) as exc:
        cli.main(["state", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for name in (
        "migrate schema-version get-state set-state get-pin set-pin get-token set-token"
        " create-work-item get-work-item set-status list-work-items link-session links-for"
        " add-failure list-failures add-run list-runs put-summary get-summary"
    ).split():
        assert name in out, name
    assert "mint-gh-token" not in out  # state's help lists only state methods

    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for name in ("mint-gh-token", "start-work", "watch", "state"):
        assert name in out, name


def test_top_level_commands_untouched(capsys, monkeypatch):
    """The existing subcommands keep their own behaviour; start-work needs a prompt."""
    import types

    fake = types.SimpleNamespace(mint_token=lambda repo: "tok", save_token=lambda repo, token=None: "/fake/path")
    monkeypatch.setattr(cli, "mint_token", fake.mint_token)
    monkeypatch.setattr(cli, "save_token", fake.save_token)
    code = cli.main(["mint-gh-token", "o/r", "--save"])
    out = capsys.readouterr()
    assert code == 0
    assert "tok" in out.out

    # start-work requires exactly one prompt source: none given -> usage error
    with pytest.raises(SystemExit) as exc:
        cli.main(["start-work", "o/r"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--prompt-file" in err and "--task" in err  # the usage line names both

    # with a prompt source it delegates and prints exactly one JSON line
    fake_work = types.SimpleNamespace(
        start_work=lambda repo, branch, **kwargs: WorkResult.running(
            "w1", "ses_worker", "openrouter/tencent/hy4", ("openrouter/~z-ai/glm-flash-latest",)
        )
    )
    monkeypatch.setattr(cli, "start_work", fake_work.start_work)
    assert cli.main(["start-work", "o/r", "--task", "do x"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1  # the one-JSON-line contract
    reply = json.loads(lines[0])
    assert reply["ok"] is True
    assert reply["work_item_id"] == "w1"
    assert reply["worker_sid"] == "ses_worker"