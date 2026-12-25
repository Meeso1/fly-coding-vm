"""vibectl metrics (per-run LLM cost), the sessions cost column, and messages."""

import contextlib
import json

from vibectl import api, cli
from vibectl.config import Config
from vibectl.fly import Runner
from vibectl.metrics import show_metrics

SCHEMA_VERSION = 2  # must match shared.CURRENT_SCHEMA_VERSION


def _cfg(dry_run=False):
    return Config(
        app="my-vm", machine_id="m", port=4096, password="x", dry_run=dry_run
    )


def _envelope(reply):
    return {"exit_code": 0, "stdout": json.dumps(reply), "stderr": ""}


class _ExecRunner:
    """Minimal stub answering `vm-tools state list-runs` (no fly/subprocess)."""

    def __init__(self, runs, dry_run=False):
        self.runs = runs
        self.cfg = _cfg(dry_run)
        self.calls: list[list[str]] = []

    def machine_id(self):
        return "m"

    def machine_exec_json(self, remote_cmd, *, sensitive=False, timeout=None):
        self.calls.append(list(remote_cmd))
        if self.cfg.dry_run:
            return {}
        method = remote_cmd[2]
        if method == "schema-version":
            return _envelope({"ok": True, "data": {"version": SCHEMA_VERSION}})
        if method == "list-runs":
            return _envelope({"ok": True, "data": self.runs})
        raise AssertionError(f"unexpected vm-tools state method: {method}")

    def machine_exec(self, remote_cmd, **kw):
        raise AssertionError("metrics must be read through machine_exec_json")


def _record(reason="idle", cost=1.25, total=None, sessions=None, id=7):
    return {
        "id": id,
        "started_at": 1_700_000_000,
        "stopped_at": 1_700_003_600,
        "reason": reason,
        "llm_cost_usd": cost,
        "total_cost_usd": total if total is not None else cost + 0.05,
        "sessions_json": json.dumps(
            sessions
            if sessions is not None
            else [{"id": "ses_1", "title": "repo work", "cost": cost, "tokens": None}]
        ),
    }


def test_show_metrics_prints_runs(capsys):
    show_metrics(
        _ExecRunner(
            [_record(), _record(reason="max_uptime", cost=0.5, total=0.55, id=8)]
        )
    )
    out = capsys.readouterr().out
    assert "run #7 2023-11-14" in out  # UTC-formatted start/stop
    assert "run #8 2023-11-14" in out
    assert "reason=idle" in out
    assert "reason=max_uptime" in out
    assert "llm_cost_usd=$1.2500" in out
    assert "llm_cost_usd=$0.5000" in out
    assert "total_cost_usd=$1.3000" in out
    assert "ses_1" in out and "repo work" in out


def test_show_metrics_reads_via_vm_tools_state(capsys):
    r = _ExecRunner([_record()])
    show_metrics(r)
    # the schema check runs first (never migrates), then list-runs
    assert r.calls == [
        ["vm-tools", "state", "schema-version"],
        ["vm-tools", "state", "list-runs"],
    ]


def test_show_metrics_tolerates_a_stale_sessions_list(capsys):
    show_metrics(_ExecRunner([_record(sessions=[])]))
    out = capsys.readouterr().out
    assert "run #7 2023-11-14" in out
    assert "ses_1" not in out

    show_metrics(_ExecRunner([_record() | {"sessions_json": "not-json"}]))
    out = capsys.readouterr().out
    assert "run #7 2023-11-14" in out  # the run row still prints
    assert "ses_1" not in out


def test_show_metrics_no_records(capsys):
    show_metrics(_ExecRunner([]))
    assert "no VM runs recorded yet" in capsys.readouterr().out


def test_dry_run_metrics_prints_fly_equivalent(monkeypatch, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.delenv("OC_PORT", raising=False)
    rc = cli.main(["--dry-run", "metrics"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "fly machine exec" in out
    assert "vm-tools state list-runs" in out  # not `cat metrics.jsonl`


def test_sessions_shows_cost_column(monkeypatch, capsys):
    # Bypass the proxy and feed a canned /api/session response.
    monkeypatch.setattr(api, "proxy_up", lambda r: contextlib.nullcontext())
    monkeypatch.setattr(
        api,
        "request",
        lambda r, m, p, **k: {
            "data": [
                {
                    "id": "ses_1",
                    "title": "work",
                    "location": {"directory": "/root/work/repo"},
                    "time": {"updated": 123},
                    "cost": 0.42,
                }
            ]
        },
    )
    api.sessions(Runner(_cfg()), as_json=False)
    out = capsys.readouterr().out
    assert "$0.4200" in out
    assert "work" in out


# --- messages (single-session metadata + conversation) -----------------------


def _session_obj():
    return {
        "data": {
            "id": "ses_1",
            "title": "anaboliq (worker)",
            "location": {"directory": "/root/work/anaboliq"},
            "outcome": "failed",
            "cost": 0.0,
            "tokens": {"input": 0, "output": 0},
            "time": {"created": 1794153952113, "updated": 1794153979172},
        }
    }


def _message_pages():
    """Canned API pages keyed by request path (newest-first, cursor-paginated)."""
    err = {
        "type": "provider.free-limit",
        "message": "Free usage limit reached.",
        "status": 429,
    }
    page1 = {
        "data": [
            {
                "id": "msg_idle",
                "type": "idle",
                "outcome": "failed",
                "time": {"created": 1794153979176},
                "error": err,
            },
            {
                "id": "msg_asst",
                "type": "assistant",
                "agent": "build",
                "model": {"id": "iceman-free", "providerID": "opencode"},
                "content": [{"type": "text", "text": "partial answer"}],
                "finish": "error",
                "error": err,
                "cost": 0.0,
                "tokens": {"input": 0, "output": 0},
                "time": {"created": 1794153979055},
            },
        ],
        "cursor": {"next": "CUR2"},
    }
    page2 = {
        "data": [
            {
                "id": "msg_user",
                "type": "user",
                "text": "do the task " + "x" * 1000,
                "time": {"created": 1794153979038},
            }
        ],
        "cursor": {"next": "CUR3"},
    }
    page3 = {"data": [], "cursor": {}}
    return {
        ("GET", "/api/session/ses_1"): _session_obj(),
        ("GET", "/api/session/ses_1/message"): page1,
        ("GET", "/api/session/ses_1/message?cursor=CUR2"): page2,
        ("GET", "/api/session/ses_1/message?cursor=CUR3"): page3,
    }


def _stub_api(monkeypatch, pages):
    monkeypatch.setattr(api, "proxy_up", lambda r: contextlib.nullcontext())
    monkeypatch.setattr(
        api, "request", lambda r, m, p, **k: pages.get((m, p), {"data": []})
    )


def test_messages_prints_metadata_and_conversation(monkeypatch, capsys):
    _stub_api(monkeypatch, _message_pages())
    api.messages(Runner(_cfg()), "ses_1")
    out = capsys.readouterr().out
    # session metadata header
    assert "session ses_1" in out
    assert "'anaboliq (worker)'" in out
    assert "/root/work/anaboliq" in out
    assert "outcome=failed" in out
    # chronological order (API is newest-first, display is oldest-first)
    assert out.index("msg_user") < out.index("msg_asst") < out.index("msg_idle")
    # assistant details + error surfaced
    assert "model=opencode/iceman-free" in out
    assert "provider.free-limit" in out and "HTTP 429" in out
    # long user text truncated by default
    assert "--full to show" in out
    assert "3 of 3 messages" in out


def test_messages_full_range_and_json(monkeypatch, capsys):
    _stub_api(monkeypatch, _message_pages())
    api.messages(Runner(_cfg()), "ses_1", full=True)
    out = capsys.readouterr().out
    assert "--full to show" not in out
    assert "x" * 1000 in out  # full text shown

    api.messages(Runner(_cfg()), "ses_1", msg_range="2:")  # from 2nd to end
    out = capsys.readouterr().out
    assert "2 of 3 messages" in out
    assert "msg_asst" in out and "msg_idle" in out and "msg_user" not in out

    api.messages(Runner(_cfg()), "ses_1", msg_range=":1")  # first 1
    out = capsys.readouterr().out
    assert "1 of 3 messages" in out
    assert "msg_user" in out and "msg_asst" not in out

    api.messages(Runner(_cfg()), "ses_1", msg_range="1:2")  # inclusive both ends
    out = capsys.readouterr().out
    assert "2 of 3 messages" in out
    assert "msg_user" in out and "msg_asst" in out and "msg_idle" not in out

    api.messages(Runner(_cfg()), "ses_1", msg_range=":")  # everything
    assert "3 of 3 messages" in capsys.readouterr().out

    api.messages(Runner(_cfg()), "ses_1", as_json=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["session"]["id"] == "ses_1"
    assert len(payload["messages"]) == 3  # raw API order preserved


def test_messages_range_validation(monkeypatch):
    import pytest

    from vibectl.config import ConfigError

    _stub_api(monkeypatch, _message_pages())
    for bad in ("1", "1:2:3", "a:b", "0:2", "1:0", "-1:2"):
        with pytest.raises(ConfigError):
            api.messages(Runner(_cfg()), "ses_1", msg_range=bad)
    # out-of-bounds values are clamped, not errors
    api.messages(Runner(_cfg()), "ses_1", msg_range="99:")
    api.messages(Runner(_cfg()), "ses_1", msg_range=":999")


def test_dry_run_messages_prints_curl_equivalents(monkeypatch, capsys):
    monkeypatch.setenv("FLY_APP", "my-vm")
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.delenv("OC_PORT", raising=False)
    rc = cli.main(["--dry-run", "messages", "ses_9"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "curl" in out
    assert "/api/session/ses_9" in out
    assert "/api/session/ses_9/message" in out
