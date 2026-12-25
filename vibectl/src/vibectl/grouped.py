"""Group sessions by work item and derive work-item status (pure, unit-testable).

Implements plan §§6 and 9 with plain dicts in, plain dicts out — no I/O — so
the grouping rules (parent chains, the shared-starter division, cost
conservation, the derived status) are unit-tested directly. ``commands.py``
feeds :func:`build_report` a fully paginated ``GET /api/session`` list, the
rows of ``list_work_items()`` and the explicit links from the VM's state DB;
``vibectl sessions --grouped`` prints the result.

Grouping (plan §5/§6)
---------------------
* Explicit links (``work_item_sessions``) are only ever written for the
  **worker** session and, in the interactive flow, the **starter** (global)
  session. Child sessions are NOT stored: they are derived by walking each
  session's public ``parentID`` chain upward until it reaches an explicitly
  linked session (the nearest linked session wins; on the same session a
  ``worker`` link is preferred over a ``starter`` link). Missing parents,
  cycles and chains that end without a link terminate safely — the session
  lands in the ``ungrouped`` bucket so no cost is silently dropped.
* Group cost = Σ member ``cost`` (per-session OpenCode costs). ``session.cost``
  excludes subagent costs (verified on this VM against the pinned
  ``OPENCODE_VERSION``), so parent + children sum without double counting. If
  a future OpenCode rolls child costs into the parent, this sum rule must
  change (see the comment next to the version pin in the Dockerfile).
* A starter session linked to N work items has its own cost — AND the costs
  of every session resolving through it (its children) — divided equally by
  N. Nothing is frozen: shares and totals are computed at read time, so they
  change as sessions accrue cost or links are added.
* Conservation: every session's cost is counted exactly once (whole, or split
  among its links), so Σ group costs (including ``ungrouped``) = Σ all
  session costs, zero-cost sessions included.

Derived status (plan §9)
------------------------
``work_items.status`` holds a positive marker only: ``pending`` at creation
and ``succeeded``, written by the agent only when the task is really complete.
The effective status is ``succeeded`` when the marker is present; ``running``
while any member session (explicit links plus their children) is running;
``pending`` only while NOTHING is linked yet (the worker session does not
exist); otherwise ``failed``. There is no ``outcome`` fallback and no
``unknown`` state: a crashed worker (marker never written) and a healthy
session whose task could not be completed both show ``failed``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

UNGROUPED = "ungrouped"
ROLE_WORKER = "worker"
ROLE_STARTER = "starter"

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"

Session = Mapping[str, Any]
Link = Mapping[str, Any]


def _as_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def session_cost(session: Session) -> float:
    """The session's own OpenCode ``cost`` (0.0 when absent/garbage)."""
    return _as_float(session.get("cost"))


def is_running(session: Session, active: set[str] | None = None) -> bool:
    """True while ``session`` has a running agent.

    ``active`` is the session-id set behind ``GET /api/session/active`` — the
    live truth (sessions missing from it are idle). Without it, fall back to
    the session row's own time markers: ``time.busy`` is the last execution
    start and ``time.idle`` the last execution end, so a start newer than the
    last end is a running turn.
    """
    if active is not None:
        return str(session.get("id")) in active
    time = session.get("time") or {}
    busy = _as_float(time.get("busy"))
    idle = _as_float(time.get("idle"))
    return busy > 0 and busy > idle


def derive_status(
    work_item: Mapping[str, Any] | None,
    members: Iterable[Session],
    *,
    link_count: int = 0,
    active: set[str] | None = None,
) -> str:
    """The effective status of one work item (plan §9).

    ``work_item`` is the DB row (``status`` holds the positive marker),
    ``members`` the sessions of its group and ``link_count`` its number of
    explicit link rows. ``succeeded`` beats everything; then ``running``
    while any member runs; ``pending`` only while nothing is linked (before
    the worker session exists); else ``failed``.
    """
    stored = str((work_item or {}).get("status") or "")
    if stored == STATUS_SUCCEEDED:
        return STATUS_SUCCEEDED
    if any(is_running(s, active) for s in members):
        return STATUS_RUNNING
    if stored == STATUS_PENDING and link_count == 0:
        return STATUS_PENDING
    return STATUS_FAILED


def _resolve(
    sid: str,
    *,
    by_id: Mapping[str, Session],
    parent_of: Mapping[str, str],
    linked: Mapping[str, Iterable[Link]],
) -> str | None:
    """The explicitly linked session ``sid`` resolves to, or None.

    Walks the ``parentID`` chain upward from ``sid`` itself. Stops at the
    first session carrying an explicit link; terminates safely on a missing
    parent (not in the paginated list), a cycle, or a root without a link.
    """
    current = sid
    seen: set[str] = set()
    while True:
        if current in linked:
            return current
        if current in seen:
            return None  # cycle in parentID
        seen.add(current)
        parent = parent_of.get(current)
        if parent is None or parent not in by_id:
            return None  # unlinked root, or a parent missing from the list
        current = parent


def _shares(resolved: str, linked: Mapping[str, Iterable[Link]]) -> list[tuple[str, float]]:
    """``(work_item_id, share)`` pairs for a session resolving to ``resolved``.

    Worker links win outright (a worker session belongs to exactly one work
    item); otherwise the starter's N work items split the cost equally.
    """
    rows = list(linked[resolved])
    workers = sorted(
        {str(r.get("work_item_id")) for r in rows if r.get("role") == ROLE_WORKER}
    )
    if workers:
        return [(wid, 1.0 / len(workers)) for wid in workers]
    starters = sorted(
        {str(r.get("work_item_id")) for r in rows if r.get("role") == ROLE_STARTER}
    )
    if starters:
        return [(wid, 1.0 / len(starters)) for wid in starters]
    return []


def _new_group(work_item: Mapping[str, Any] | None, work_item_id: str) -> dict:
    item = work_item or {}
    return {
        "work_item_id": work_item_id,
        "repo": item.get("repo"),
        "source": item.get("source"),
        "stored_status": item.get("status"),
        "starter_session_id": item.get("starter_session_id"),
        "status": "",
        "link_count": 0,
        "cost": 0.0,
        "sessions": [],
    }


def build_report(
    sessions: Iterable[Session],
    work_items: Iterable[Mapping[str, Any]],
    links: Mapping[str, Iterable[Link]],
    *,
    active: set[str] | None = None,
) -> dict:
    """Group ``sessions`` by work item; return the report ``sessions --grouped`` prints.

    ``links`` maps a linked session id to its explicit link rows
    (``work_item_id``, ``session_id``, ``role``) — from ``links_for``. The
    result holds one group per work item (in ``work_items`` order), an
    ``ungrouped`` bucket (None when empty) and the cost totals, which always
    satisfy ``total_cost == Σ all session costs``.
    """
    session_list = [s for s in sessions if isinstance(s, Mapping) and s.get("id")]
    by_id = {str(s["id"]): s for s in session_list}
    parent_of = {
        str(s["id"]): str(s["parentID"])
        for s in session_list
        if s.get("parentID")
    }
    linked: dict[str, list[Link]] = {
        str(sid): [row for row in rows if isinstance(row, Mapping)]
        for sid, rows in links.items()
    }
    linked = {sid: rows for sid, rows in linked.items() if rows}

    items = {str(w.get("id")): w for w in work_items if w.get("id")}
    groups: dict[str, dict] = {wid: _new_group(w, wid) for wid, w in items.items()}
    links_per_item: dict[str, int] = {}
    for rows in linked.values():
        for row in rows:
            wid = str(row.get("work_item_id"))
            links_per_item[wid] = links_per_item.get(wid, 0) + 1

    def group_for(work_item_id: str) -> dict:
        return groups.setdefault(
            work_item_id, _new_group(items.get(work_item_id), work_item_id)
        )

    for session in session_list:
        sid = str(session["id"])
        resolved = _resolve(sid, by_id=by_id, parent_of=parent_of, linked=linked)
        pairs = _shares(resolved, linked) if resolved is not None else []
        if not pairs:
            pairs = [(UNGROUPED, 1.0)]
        cost = session_cost(session)
        for wid, share in pairs:
            group = group_for(wid)
            group["sessions"].append(
                {
                    "id": sid,
                    "title": session.get("title", ""),
                    "cost": cost,
                    "share": share,
                }
            )
            group["cost"] += cost * share

    for group in groups.values():
        group["cost"] = round(group["cost"], 10)
        wid = group["work_item_id"]
        group["link_count"] = links_per_item.get(wid, 0)
        if wid != UNGROUPED:
            group["status"] = derive_status(
                items.get(wid), group["sessions"], link_count=group["link_count"], active=active
            )

    ordered = [groups[wid] for wid in items if wid in groups]
    ordered += [
        g for wid, g in groups.items() if wid not in items and wid != UNGROUPED
    ]
    ungrouped = groups.get(UNGROUPED)
    if ungrouped is not None and not ungrouped["sessions"]:
        ungrouped = None
    grouped_cost = round(sum(g["cost"] for g in ordered), 10)
    ungrouped_cost = ungrouped["cost"] if ungrouped else 0.0
    return {
        "groups": ordered,
        "ungrouped": ungrouped,
        "session_count": len(session_list),
        "grouped_cost": grouped_cost,
        "ungrouped_cost": ungrouped_cost,
        "total_cost": round(grouped_cost + ungrouped_cost, 10),
    }


def report_rows(report: Mapping[str, Any]) -> list[list[str]]:
    """The human rows of a report: one per work item, then ``ungrouped``."""
    rows: list[list[str]] = []
    for group in report.get("groups") or []:
        rows.append(_row(group))
    ungrouped = report.get("ungrouped")
    if ungrouped:
        rows.append(_row(ungrouped))
    return rows


def _row(group: Mapping[str, Any]) -> list[str]:
    sessions = group.get("sessions") or []
    sids = ", ".join(str(s.get("id")) for s in sessions[:3])
    if len(sessions) > 3:
        sids += f" +{len(sessions) - 3} more"
    return [
        str(group.get("work_item_id", "")),
        str(group.get("status") or "-"),
        f"${_as_float(group.get('cost')):.4f}",
        str(group.get("repo") or "-"),
        f"{len(sessions)}",
        sids or "-",
    ]


def total_line(report: Mapping[str, Any]) -> str:
    """One conservation line: total = grouped + ungrouped, over N sessions."""
    return (
        f"total ${_as_float(report.get('total_cost')):.4f} = "
        f"grouped ${_as_float(report.get('grouped_cost')):.4f} + "
        f"ungrouped ${_as_float(report.get('ungrouped_cost')):.4f} "
        f"({_as_float(report.get('session_count')):.0f} sessions)"
    )


__all__ = [
    "UNGROUPED",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_RUNNING",
    "STATUS_SUCCEEDED",
    "build_report",
    "derive_status",
    "is_running",
    "report_rows",
    "session_cost",
    "total_line",
]
