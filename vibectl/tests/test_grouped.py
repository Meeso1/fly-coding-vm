"""`vibectl sessions --grouped`: work-item grouping, cost conservation, derived status."""

import itertools
import random

import pytest

from vibectl import grouped
from vibectl.grouped import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    UNGROUPED,
    build_report,
    derive_status,
    is_running,
    report_rows,
    total_line,
)


def _s(sid, cost=0.0, parent=None, title=None, **extra):
    s = {"id": sid, "title": title or sid, "cost": cost}
    if parent:
        s["parentID"] = parent
    s.update(extra)
    return s


def _item(wid, status="pending", repo="o/r", **extra):
    row = {
        "id": wid,
        "prompt": "do it",
        "repo": repo,
        "branch": None,
        "status": status,
        "source": "cli",
        "starter_session_id": None,
        "created_at": 1.0,
        "updated_at": 1.0,
    }
    row.update(extra)
    return row


def _link(wid, sid, role):
    return {"work_item_id": wid, "session_id": sid, "role": role, "created_at": 1.0}


def _groups(report):
    return {g["work_item_id"]: g for g in report["groups"]}


# --- grouping: explicit links plus their parentID chains -----------------------


def test_worker_chain_joins_the_group_and_sums_member_costs():
    sessions = [
        _s("w", 1.0),  # the worker (explicit link)
        _s("c", 2.0, parent="w"),  # child
        _s("g", 0.5, parent="c"),  # grandchild: two hops up the chain
        _s("x", 9.0, parent="nobody-in-list"),  # missing parent -> ungrouped
    ]
    links = {"w": [_link("wi", "w", "worker")]}
    report = build_report(sessions, [_item("wi")], links)
    (group,) = report["groups"]
    assert group["work_item_id"] == "wi" and group["cost"] == 3.5
    assert sorted(s["id"] for s in group["sessions"]) == ["c", "g", "w"]
    assert all(s["share"] == 1.0 for s in group["sessions"])
    assert report["ungrouped"]["cost"] == 9.0
    assert report["session_count"] == 4


def test_shared_starter_cost_is_divided_equally_by_its_work_items():
    # starter s (and its child s1) is linked to TWO work items: each gets
    # (4.0 + 2.0) / 2 = 3.0; the workers stay whole. Nothing is frozen.
    sessions = [
        _s("s", 4.0), _s("s1", 2.0, parent="s"),
        _s("w1", 1.0), _s("w2", 2.0), _s("c2", 0.25, parent="w2"),
    ]
    links = {
        "s": [_link("wi1", "s", "starter"), _link("wi2", "s", "starter")],
        "w1": [_link("wi1", "w1", "worker")],
        "w2": [_link("wi2", "w2", "worker")],
    }
    report = build_report(sessions, [_item("wi1"), _item("wi2")], links)
    groups = _groups(report)
    assert groups["wi1"]["cost"] == 4.0  # 1.0 + 3.0
    assert groups["wi2"]["cost"] == 5.25  # 2.0 + 0.25 (child) + 3.0 (half of 6.0)
    assert {s["id"]: s["share"] for s in groups["wi1"]["sessions"]} == {"w1": 1.0, "s": 0.5, "s1": 0.5}
    assert report["ungrouped"] is None
    assert report["grouped_cost"] == 9.25 and report["total_cost"] == 9.25  # 1 + 2.25 + 6.0


def test_division_is_recomputed_when_a_third_link_appears():
    sessions = [_s("s", 3.0), _s("w", 0.0)]
    two = {"s": [_link("a", "s", "starter"), _link("b", "s", "starter")], "w": [_link("a", "w", "worker")]}
    report = build_report(sessions, [_item("a"), _item("b")], two)
    assert _groups(report)["b"]["cost"] == 1.5
    three = {"s": two["s"] + [_link("c", "s", "starter")], "w": two["w"]}
    report = build_report(sessions, [_item("a"), _item("b"), _item("c")], three)
    assert _groups(report)["b"]["cost"] == 1.0  # read-time division, not frozen


def test_a_worker_link_outranks_a_starter_link_on_the_same_session():
    sessions = [_s("x", 3.0)]
    links = {"x": [_link("wi2", "x", "starter"), _link("wi1", "x", "worker")]}
    report = build_report(sessions, [_item("wi1"), _item("wi2")], links)
    groups = _groups(report)
    assert groups["wi1"]["cost"] == 3.0 and groups["wi2"]["cost"] == 0.0


def test_unresolvable_sessions_land_in_one_ungrouped_bucket():
    sessions = [
        _s("loose", 1.0),  # no link, no parent
        _s("orphan", 2.0, parent="gone"),  # parent missing from the listing
        _s("c1", 4.0, parent="c2"), _s("c2", 8.0, parent="c1"),  # a cycle
        _s("under-root", 16.0, parent="root"), _s("root", 32.0),  # unlinked root
    ]
    report = build_report(sessions, [], {})
    assert report["groups"] == []
    bucket = report["ungrouped"]
    assert sorted(s["id"] for s in bucket["sessions"]) == [
        "c1", "c2", "loose", "orphan", "root", "under-root"
    ]
    assert bucket["cost"] == 63.0 and report["ungrouped_cost"] == 63.0
    assert report["total_cost"] == 63.0


def test_links_to_unknown_work_items_still_form_a_group():
    report = build_report([_s("w", 1.0)], [], {"w": [_link("ghost", "w", "worker")]})
    (group,) = report["groups"]
    assert group["work_item_id"] == "ghost" and group["repo"] is None
    assert group["status"] == STATUS_FAILED  # linked, nothing running, no marker


def test_link_count_counts_every_explicit_link_row():
    links = {"s": [_link("a", "s", "starter"), _link("b", "s", "starter")], "w": [_link("a", "w", "worker")]}
    report = build_report([_s("s"), _s("w")], [_item("a"), _item("b")], links)
    groups = _groups(report)
    assert groups["a"]["link_count"] == 2 and groups["b"]["link_count"] == 1


# --- conservation ----------------------------------------------------------------


def test_every_session_cost_is_counted_exactly_once():
    rng = random.Random(7)
    sessions = []
    for i in range(60):
        parent = f"s{rng.randrange(-3, i)}" if i and rng.random() < 0.6 else None  # some missing
        sessions.append(_s(f"s{i}", round(rng.random() * 5, 3), parent=parent))
    sessions += [_s("zero-a"), _s("zero-b", parent="s0")]  # zero-cost rows count too
    links = {}
    for sid in ("s0", "s1", "s2", "s3"):
        links[sid] = [_link("a", sid, "starter")]
    links["s4"] = [_link("b", "s4", "worker")]
    links["s5"] = [_link("b", "s5", "worker")]  # a worker link shared by two? no: two rows
    report = build_report(sessions, [_item("a"), _item("b")], links)
    total = sum(float(s["cost"]) for s in sessions)
    assert report["session_count"] == len(sessions)
    assert report["total_cost"] == pytest.approx(total)
    assert report["grouped_cost"] + report["ungrouped_cost"] == pytest.approx(total)
    # every session appears in exactly one group (whole) or split with shares summing to 1
    seen: dict[str, float] = {}
    for group in itertools.chain(report["groups"], [report["ungrouped"]] if report["ungrouped"] else []):
        for s in group["sessions"]:
            seen[s["id"]] = seen.get(s["id"], 0.0) + s["share"]
    assert seen == {s["id"]: 1.0 for s in sessions}


# --- derived status (plan §9) -----------------------------------------------------


def test_is_running_uses_the_active_set_or_the_time_markers():
    assert is_running({"id": "a"}, active={"a"}) is True
    assert is_running({"id": "a", "time": {"busy": 10, "idle": 5}}, active=set()) is False
    assert is_running({"id": "a", "time": {"busy": 10, "idle": 5}}) is True  # busy > idle
    assert is_running({"id": "a", "time": {"busy": 5, "idle": 10}}) is False
    assert is_running({"id": "a"}) is False  # no markers, no active set -> idle


def test_status_pending_only_until_something_is_linked():
    assert derive_status(_item("wi"), [], link_count=0) == STATUS_PENDING
    assert derive_status(_item("wi"), [], link_count=1) == STATUS_FAILED
    assert derive_status(_item("wi"), [_s("w")], link_count=1) == STATUS_FAILED
    # a link to a work item that has no row: nothing exists to be "pending"
    assert derive_status(None, [], link_count=1) == STATUS_FAILED


def test_status_running_while_any_member_session_runs():
    members = [_s("w"), _s("c", parent="w")]
    assert derive_status(_item("wi"), members, link_count=1, active={"c"}) == STATUS_RUNNING
    assert derive_status(_item("wi"), members, link_count=1, active={"zzz"}) == STATUS_FAILED
    # without the active set, a busy member counts as running
    busy = [_s("w"), _s("c", parent="w", time={"busy": 9, "idle": 3})]
    assert derive_status(_item("wi"), busy, link_count=1) == STATUS_RUNNING


def test_status_succeeded_beats_running_and_is_marker_only():
    assert derive_status(_item("wi", "succeeded"), [_s("w")], link_count=1, active={"w"}) == STATUS_SUCCEEDED
    assert derive_status(_item("wi", "failed"), [_s("w")], link_count=1) == STATUS_FAILED


def test_status_has_no_outcome_fallback_and_no_unknown():
    # A worker session that ENDED FINE (outcome "completed"/"success") but
    # whose agent never wrote the marker is FAILED — the healthy-session-
    # but-blocked case; there is no `unknown` state either.
    for outcome in ("completed", "success", "idle", "error", None):
        members = [_s("w", outcome=outcome, time={"busy": 1, "idle": 2})]
        assert derive_status(_item("wi"), members, link_count=1) == STATUS_FAILED
    report = build_report([_s("w", outcome="success")], [_item("wi")], {"w": [_link("wi", "w", "worker")]})
    (group,) = report["groups"]
    assert group["status"] == STATUS_FAILED and group["stored_status"] == "pending"
    assert {"pending", "running", "succeeded", "failed"} == {
        STATUS_PENDING, STATUS_RUNNING, STATUS_SUCCEEDED, STATUS_FAILED
    }


def test_report_carries_the_effective_status_per_work_item():
    sessions = [
        _s("done"), _s("live"), _s("dead"), _s("idle"),
    ]
    items = [_item("a", "succeeded"), _item("b"), _item("c"), _item("d")]
    links = {
        "done": [_link("a", "done", "worker")],
        "live": [_link("b", "live", "worker")],
        "dead": [_link("c", "dead", "worker")],
    }
    report = build_report(sessions, items, links, active={"live"})
    groups = _groups(report)
    assert [groups[w]["status"] for w in "abcd"] == ["succeeded", "running", "failed", "pending"]


# --- rendering ------------------------------------------------------------------


def test_report_rows_and_total_line():
    sessions = [_s("w", 1.0), _s("c", 2.0, parent="w"), _s("u", 0.5)]
    links = {"w": [_link("wi", "w", "worker")]}
    report = build_report(sessions, [_item("wi", repo="me/repo")], links, active={"w"})
    rows = report_rows(report)
    assert rows[0][0] == "wi" and rows[0][1] == "running" and rows[0][2] == "$3.0000"
    assert rows[0][3] == "me/repo" and rows[0][4] == "2"
    assert rows[1][0] == UNGROUPED and rows[1][4] == "1"
    assert total_line(report) == "total $3.5000 = grouped $3.0000 + ungrouped $0.5000 (3 sessions)"
    assert "build_report" in grouped.__all__ and "derive_status" in grouped.__all__
