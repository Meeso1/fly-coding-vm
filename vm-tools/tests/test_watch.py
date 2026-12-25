"""Unit tests for the idle watcher: boot-scoped connect pins and per-run LLM cost metrics."""

import contextlib
import json
import types

import httpx
import pytest
from shared import SqliteStore, migrate

from vm_tools import watch


class _LoopBreak(Exception):
    """Raised from a fake time.sleep to break run()'s infinite loop."""


class _Clock:
    def __init__(self, start, stop_after=None):
        self.t = float(start)
        self.sleeps = 0
        self.stop_after = stop_after

    def time(self):
        return self.t

    def strftime(self, fmt):
        return "2026-01-01T00:00:00+0000"

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s
        self.sleeps += 1
        if self.stop_after is not None and self.sleeps >= self.stop_after:
            raise _LoopBreak


def _patch_time(monkeypatch, start=1_000_000, stop_after=None):
    clock = _Clock(start, stop_after)
    mod = types.SimpleNamespace(
        time=clock.time, sleep=clock.sleep, strftime=clock.strftime, monotonic=clock.monotonic
    )
    monkeypatch.setattr(watch, "time", mod)
    return clock


class _BrokenStore:
    """A store whose every call fails (unmigrated DB, deleted volume, ...)."""

    def get_state(self, key):
        raise RuntimeError("no such table: state")

    def get_pin(self):
        raise RuntimeError("no such table: state")

    def add_run(self, *args):
        raise RuntimeError("no such table: metric_runs")


@pytest.fixture
def store(tmp_path):
    """A migrated state DB for the watcher (password, boot_id, pin, runs)."""
    store = SqliteStore(tmp_path / "state" / "state.db")
    migrate(store.db_path)
    store.set_state("boot_id", "boot-1")
    return store


def _pin(store, expiry, boot_id="boot-1"):
    store.set_pin(float(expiry), boot_id)


# --- pin_valid -------------------------------------------------------------


def test_pin_valid_missing(store):
    assert watch.pin_valid(store, now=1000) is False


def test_pin_valid_expired(store):
    _pin(store, 900)  # <= now
    assert watch.pin_valid(store, now=1000) is False


def test_pin_valid_fresh_same_boot(store):
    _pin(store, 2000)  # > now, written by the current boot
    assert watch.pin_valid(store, now=1000) is True


def test_pin_valid_ignores_previous_boot(store):
    # Unexpired, but written by an earlier boot (the machine restarted) -> ignore.
    _pin(store, 2000, boot_id="boot-0")
    assert watch.pin_valid(store, now=1000) is False


def test_pin_valid_without_current_boot_id(store):
    # No boot_id state row: nothing can prove the pin is from this boot.
    _pin(store, 2000)
    store.set_state("boot_id", "")
    assert watch.pin_valid(store, now=1000) is False


def test_pin_valid_unparseable_expiry(store):
    store.set_state("connect_pin", "garbage")
    assert watch.pin_valid(store, now=1000) is False


def test_pin_valid_survives_store_error():
    assert watch.pin_valid(_BrokenStore(), now=1000) is False


def test_pin_is_valid_is_pure():
    valid = {"expiry": 2000.0, "boot_id": "b-1"}
    assert watch.pin_is_valid(valid, "b-1", now=1000) is True
    assert watch.pin_is_valid(valid, "b-2", now=1000) is False  # other boot
    assert watch.pin_is_valid(valid, None, now=1000) is False  # unknown boot
    assert watch.pin_is_valid(valid, "b-1", now=2000) is False  # expiry <= now
    assert watch.pin_is_valid(None, "b-1", now=1000) is False
    assert watch.pin_is_valid({"expiry": "x", "boot_id": "b-1"}, "b-1", now=1000) is False


def test_read_state_fails_open(store):
    assert watch.read_state(store, "missing") is None
    assert watch.read_state(_BrokenStore(), "opencode_password") is None


# --- compute_busy ----------------------------------------------------------


def test_compute_busy_pinned():
    assert watch.compute_busy(0, 0, 1e9, 15, True) is True


def test_compute_busy_running():
    assert watch.compute_busy(1, 0, 1e9, 15, False) is True


def test_compute_busy_recently_updated():
    now = 1e9
    assert watch.compute_busy(0, now * 1000 - 1000, now, 15, False) is True


def test_compute_busy_idle():
    assert watch.compute_busy(0, 0, 1e9, 15, False) is False


# --- session_costs / append_metrics ----------------------------------------


def test_session_costs_sums_and_breakdown(monkeypatch):
    monkeypatch.setattr(
        watch,
        "all_sessions",
        lambda c: [
            {"id": "a", "title": "A", "cost": 1.0, "tokens": {"input": 5}},
            {"id": "b", "title": "B", "cost": 2.5},
            {"id": "c"},  # missing cost -> 0
        ],
    )
    total, rows = watch.session_costs(object())
    assert total == 3.5
    assert rows[0] == {"id": "a", "title": "A", "cost": 1.0, "tokens": {"input": 5}}
    assert rows[2]["cost"] == 0.0
    assert rows[2]["tokens"] is None


def test_all_sessions_follows_cursor_pagination():
    pages = [
        ({"limit": "200"}, {"data": [{"id": "a"}], "cursor": {"next": "CUR2"}}),
        ({"limit": "200", "cursor": "CUR2"}, {"data": [{"id": "b"}], "cursor": {"next": "CUR3"}}),
        ({"limit": "200", "cursor": "CUR3"}, {"data": [{"id": "c"}]}),
    ]
    calls = []

    def handler(request):
        params = dict(request.url.params)
        expected_params, body = pages[len(calls)]
        calls.append(params)
        assert params == expected_params
        return httpx.Response(200, json=body)

    with httpx.Client(
        base_url="http://127.0.0.1:4096", transport=httpx.MockTransport(handler)
    ) as client:
        sessions = watch.all_sessions(client)
    assert [s["id"] for s in sessions] == ["a", "b", "c"]
    assert len(calls) == 3


def test_append_metrics_writes_one_run(store):
    row = watch.append_metrics(
        store, started=100, reason="idle", llm_cost_usd=3.5, sessions=[{"id": "a", "cost": 3.5}]
    )
    runs = store.list_runs()
    assert len(runs) == 1
    rec = runs[0]
    assert rec["id"] == row["id"] == 1
    assert rec["started_at"] == 100
    assert "stopped_at" in rec
    assert rec["reason"] == "idle"
    assert rec["llm_cost_usd"] == 3.5
    assert rec["total_cost_usd"] == 3.5
    assert json.loads(rec["sessions_json"]) == [{"id": "a", "cost": 3.5}]


def test_append_metrics_appends(store):
    first = watch.append_metrics(store, started=1, reason="idle", llm_cost_usd=1, sessions=[])
    second = watch.append_metrics(store, started=2, reason="max_uptime", llm_cost_usd=2, sessions=[])
    assert (first["id"], second["id"]) == (1, 2)
    assert [r["reason"] for r in store.list_runs()] == ["idle", "max_uptime"]


def test_append_metrics_writes_no_loose_file(store):
    watch.append_metrics(store, started=1, reason="idle", llm_cost_usd=1, sessions=[])
    assert not (store.db_path.parent / "metrics.jsonl").exists()


def test_append_metrics_survives_store_error():
    assert watch.append_metrics(_BrokenStore(), started=1, reason="idle", llm_cost_usd=1, sessions=[]) is None


def test_record_run_metrics_collects_and_writes(store, monkeypatch):
    monkeypatch.setattr(watch, "oc_client", lambda p, pw: contextlib.nullcontext(object()))
    monkeypatch.setattr(
        watch, "all_sessions", lambda c: [{"id": "s1", "title": "T", "cost": 2.0}]
    )
    watch.record_run_metrics(4096, "pw", 100, "idle", store)
    rec = store.list_runs()[0]
    assert rec["reason"] == "idle"
    assert rec["llm_cost_usd"] == 2.0
    assert json.loads(rec["sessions_json"])[0]["id"] == "s1"


def test_record_run_metrics_survives_api_error(store, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("api down")

    monkeypatch.setattr(watch, "oc_client", boom)
    watch.record_run_metrics(4096, "pw", 100, "max_uptime", store)
    rec = store.list_runs()[0]
    assert rec["reason"] == "max_uptime"
    assert rec["llm_cost_usd"] == 0.0
    assert json.loads(rec["sessions_json"]) == []


# --- run() integration -----------------------------------------------------


def _patch_api(monkeypatch, sessions):
    monkeypatch.setattr(watch, "stop_machine", lambda: None)
    monkeypatch.setattr(watch, "oc_client", lambda p, pw: contextlib.nullcontext(object()))
    monkeypatch.setattr(watch, "active_count", lambda c: 0)
    monkeypatch.setattr(watch, "all_sessions", lambda c: sessions)


def test_run_reads_password_and_start_from_the_db(store, monkeypatch):
    _patch_time(monkeypatch, start=5_000_000)
    store.set_state("opencode_password", "pw-from-db")
    store.set_state("started_at", "4999000")  # 1000 s before the fake clock
    seen = {}

    def fake_client(port, password):
        seen[port] = password
        return contextlib.nullcontext(object())

    monkeypatch.setattr(watch, "stop_machine", lambda: None)
    monkeypatch.setattr(watch, "oc_client", fake_client)
    monkeypatch.setattr(watch, "active_count", lambda c: 0)
    monkeypatch.setattr(watch, "all_sessions", lambda c: [])
    rc = watch.run(idle_minutes=0, max_uptime_hours=12, port=4096, poll_seconds=1, store=store)
    assert rc == 0
    assert seen == {4096: "pw-from-db"}
    rec = store.list_runs()[0]
    assert (rec["started_at"], rec["reason"]) == (4999000, "idle")


def test_run_without_password_is_fail_open_busy(store, monkeypatch):
    _patch_time(monkeypatch, stop_after=2)
    stops = {"n": 0}
    monkeypatch.setattr(watch, "stop_machine", lambda: stops.__setitem__("n", stops["n"] + 1))
    monkeypatch.setattr(watch, "oc_client", lambda p, pw: contextlib.nullcontext(object()))
    with pytest.raises(_LoopBreak):
        watch.run(idle_minutes=0, max_uptime_hours=12, port=4096, poll_seconds=1, store=store)
    assert stops["n"] == 0  # no stored password -> never idle-stop


def test_run_idle_stops_and_records_metrics(store, monkeypatch):
    _patch_time(monkeypatch)
    _patch_api(monkeypatch, [{"id": "s", "title": "T", "cost": 1.5}])
    rc = watch.run(
        idle_minutes=0, max_uptime_hours=12, port=4096, poll_seconds=1,
        store=store, password="pw",
    )
    assert rc == 0
    rec = store.list_runs()[0]
    assert rec["reason"] == "idle"
    assert rec["llm_cost_usd"] == 1.5


def test_run_max_uptime_records_reason(store, monkeypatch):
    _patch_time(monkeypatch)
    _patch_api(monkeypatch, [])
    rc = watch.run(
        idle_minutes=15, max_uptime_hours=0, port=4096, poll_seconds=1,
        store=store, password="pw",
    )
    assert rc == 0
    rec = store.list_runs()[0]
    assert rec["reason"] == "max_uptime"


def test_run_valid_pin_prevents_idle_stop(store, monkeypatch):
    _pin(store, 9999999999)  # far-future, unexpired, current boot
    _patch_time(monkeypatch, stop_after=3)
    stops = {"n": 0}
    monkeypatch.setattr(watch, "stop_machine", lambda: stops.__setitem__("n", stops["n"] + 1))
    monkeypatch.setattr(watch, "oc_client", lambda p, pw: contextlib.nullcontext(object()))
    monkeypatch.setattr(watch, "active_count", lambda c: 0)
    monkeypatch.setattr(watch, "all_sessions", lambda c: [])
    with pytest.raises(_LoopBreak):
        watch.run(
            idle_minutes=0, max_uptime_hours=12, port=4096, poll_seconds=1,
            store=store, password="pw",
        )
    assert stops["n"] == 0  # never idle-stopped while connected
    assert store.list_runs() == []  # no stop -> no metrics row


def test_run_stale_boot_pin_does_not_suspend_idle_stop(store, monkeypatch):
    _pin(store, 9999999999, boot_id="boot-previous")  # unexpired but from an earlier boot
    _patch_time(monkeypatch)
    _patch_api(monkeypatch, [])
    rc = watch.run(
        idle_minutes=0, max_uptime_hours=12, port=4096, poll_seconds=1,
        store=store, password="pw",
    )
    assert rc == 0
    assert [r["reason"] for r in store.list_runs()] == ["idle"]
