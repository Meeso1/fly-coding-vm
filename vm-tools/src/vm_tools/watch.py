"""Idle watcher: stop this Fly Machine when no OpenCode session is busy.

"Busy" = any session in ``GET /api/session/active`` is ``running``, OR any
session in ``GET /api/session`` (fully cursor-paginated) has ``time.updated``
within the idle window, OR a live *connect pin* exists (a ``vibectl connect``
client is attached) — so reading results between prompts does not stop the VM,
multiple sessions all count, and a connected client is never cut off.

Stop = POST to the in-guest Machines API unix socket ``/.fly/api``; compute is
billed per second, so billing stops when the machine reaches ``stopped``. Right
before stopping, one ``metric_runs`` row is written to the shared state DB
capturing the total OpenCode LLM cost observed for this VM run (start -> stop).

The watcher reads everything it needs from the shared state DB
(``$VM_STATE_DIR/state.db``): the OpenCode password, ``started_at``, the
connect pin and the current ``boot_id``. A pin is live only while its expiry
is in the future AND it was written by the current boot (``pin.boot_id ==
state.boot_id``), so a pin left behind by an earlier boot never counts.

Fail-open: if the OpenCode API is unreachable/unparseable, the machine is
treated as busy (the max-uptime backstop still applies).
"""

from __future__ import annotations

import json
import os
import time

import httpx
from shared import SqliteStore, StateStore

FLY_API_SOCKET = os.environ.get("FLY_API_SOCKET", "/.fly/api")
PASSWORD_KEY = "opencode_password"
STARTED_KEY = "started_at"
BOOT_ID_KEY = "boot_id"


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} watcher: {msg}", flush=True)


def oc_client(port: int, password: str) -> httpx.Client:
    return httpx.Client(
        base_url=f"http://127.0.0.1:{port}",
        auth=("opencode", password),
        timeout=10,
    )


def active_count(client: httpx.Client) -> int:
    """Number of currently running sessions (GET /api/session/active)."""
    r = client.get("/api/session/active")
    r.raise_for_status()
    return len(r.json().get("data") or {})


def all_sessions(client: httpx.Client, page_size: int = 200) -> list[dict]:
    """GET /api/session with full cursor pagination (follows cursor.next)."""
    sessions: list[dict] = []
    cursor: str | None = None
    while True:
        params: dict[str, str] = {"limit": str(page_size)}
        if cursor:
            params["cursor"] = cursor
        r = client.get("/api/session", params=params)
        r.raise_for_status()
        body = r.json()
        sessions.extend(body.get("data") or [])
        cursor = (body.get("cursor") or {}).get("next")
        if not cursor:
            return sessions


def last_updated_ms(sessions: list[dict]) -> int:
    """Newest session time.updated (epoch ms) across all sessions."""
    return max((s.get("time", {}).get("updated", 0) for s in sessions), default=0)


# --- connect pin -----------------------------------------------------------


def read_state(store: StateStore, key: str) -> str | None:
    """One single-valued state row, or ``None`` when it is absent or unreadable."""
    try:
        return store.get_state(key)
    except Exception as exc:
        log(f"could not read {key} from the state DB: {exc}")
        return None


def pin_is_valid(pin: dict | None, boot_id: str | None, *, now: float) -> bool:
    """True while the pin is unexpired AND was written by the current boot.

    ``pin`` is ``{"expiry": float, "boot_id": str}`` (``StateStore.get_pin()``)
    and ``boot_id`` the current ``boot_id`` state row. A missing/unparseable
    pin, an expiry that has passed, or a pin from another boot (the machine was
    restarted since it was written) are all invalid.
    """
    if not pin:
        return False
    try:
        expiry = float(pin.get("expiry"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if expiry <= now:
        return False
    return bool(boot_id) and pin.get("boot_id") == boot_id


def pin_valid(store: StateStore, *, now: float | None = None) -> bool:
    """True while a live connect pin exists in the state DB (expiry + boot check)."""
    now = time.time() if now is None else now
    try:
        pin = store.get_pin()
    except Exception as exc:
        log(f"could not read connect pin (treated as no pin): {exc}")
        return False
    return pin_is_valid(pin, read_state(store, BOOT_ID_KEY), now=now)


def compute_busy(
    running: int, last_ms: int, now: float, idle_minutes: int, pinned: bool
) -> bool:
    """Busy = a running session, a recently-updated session, or a live pin."""
    if pinned or running > 0:
        return True
    return (now * 1000 - last_ms) < idle_minutes * 60 * 1000


# --- per-run LLM cost metrics ----------------------------------------------


def _as_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def session_costs(client: httpx.Client) -> tuple[float, list[dict]]:
    """Sum the per-session `cost` and return (total, per-session rows)."""
    total = 0.0
    rows: list[dict] = []
    for s in all_sessions(client):
        cost = _as_float(s.get("cost"))
        total += cost
        rows.append(
            {
                "id": s.get("id", ""),
                "title": s.get("title", ""),
                "cost": cost,
                "tokens": s.get("tokens"),
            }
        )
    return total, rows


def append_metrics(
    store: StateStore,
    *,
    started: int,
    reason: str,
    llm_cost_usd: float,
    sessions: list[dict],
) -> dict | None:
    """Record one VM run (start -> stop) as a ``metric_runs`` row.

    ``total_cost_usd`` equals ``llm_cost_usd``: the only cost observed is the
    per-session OpenCode cost. Returns the ``{"id": ...}`` of the new row, or
    ``None`` when the row could not be written (logged, never raised).
    """
    stopped_at = int(time.time())
    try:
        return store.add_run(
            started, stopped_at, reason, llm_cost_usd, llm_cost_usd, json.dumps(sessions)
        )
    except Exception as exc:
        log(f"could not write metrics: {exc}")
        return None


def record_run_metrics(
    port: int, password: str, started: int, reason: str, store: StateStore
) -> None:
    """Collect session costs and record a metrics row, right before stopping."""
    try:
        if password:
            with oc_client(port, password) as client:
                total, rows = session_costs(client)
        else:
            total, rows = 0.0, []
    except Exception as exc:
        log(f"could not collect session costs for metrics: {exc}")
        total, rows = 0.0, []
    append_metrics(
        store, started=started, reason=reason, llm_cost_usd=total, sessions=rows
    )


# --- machine stop ----------------------------------------------------------


def stop_machine() -> None:
    """Stop this machine via the in-guest Machines API unix socket."""
    app = os.environ.get("FLY_APP_NAME", "")
    machine = os.environ.get("FLY_MACHINE_ID", "")
    transport = httpx.HTTPTransport(uds=FLY_API_SOCKET)
    with httpx.Client(transport=transport, base_url="http://flaps", timeout=10) as client:
        r = client.post(f"/v1/apps/{app}/machines/{machine}/stop")
    log(f"stop request via {FLY_API_SOCKET} -> HTTP {r.status_code}")


def _as_int(value: object) -> int | None:
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def run(
    *,
    idle_minutes: int = 15,
    max_uptime_hours: int = 12,
    port: int = 4096,
    poll_seconds: int = 30,
    store: StateStore | None = None,
    password: str | None = None,
) -> int:
    """Watch until the machine may be stopped; returns after the stop request.

    Password, ``started_at`` and the connect pin come from the state DB. An
    explicit ``password`` overrides the stored one; no password means the
    fail-open "always busy" behaviour below.
    """
    store = store or SqliteStore()
    if password is None:
        password = read_state(store, PASSWORD_KEY) or ""

    started = _as_int(read_state(store, STARTED_KEY))
    if started is None:
        started = int(time.time())
        try:
            store.set_state(STARTED_KEY, str(started))
        except Exception as exc:
            log(f"could not store started_at: {exc}")

    log(
        f"watching OpenCode on :{port} "
        f"(idle={idle_minutes} min, max uptime={max_uptime_hours} h, poll={poll_seconds} s)"
    )
    idle_since: float | None = None
    was_pinned = False

    while True:
        now = time.time()
        if now - started >= max_uptime_hours * 3600:
            log(f"max uptime {max_uptime_hours}h reached")
            record_run_metrics(port, password, started, "max_uptime", store)
            stop_machine()
            return 0

        pinned = pin_valid(store, now=now)
        if pinned and not was_pinned:
            log("connect pin active; idle-stop suspended")
        elif was_pinned and not pinned:
            log("connect pin cleared")
        was_pinned = pinned

        busy = True  # fail-open default (also covers "no password" case)
        if password:
            try:
                with oc_client(port, password) as client:
                    running = active_count(client)
                    sessions = all_sessions(client)
                last_ms = last_updated_ms(sessions)
                busy = compute_busy(running, last_ms, now, idle_minutes, pinned)
            except Exception as exc:
                log(f"OpenCode API error (fail-open, treating as busy): {exc}")
        if pinned:
            busy = True

        if busy:
            if idle_since is not None:
                log("activity detected; idle timer reset")
            idle_since = None
        else:
            if idle_since is None:
                idle_since = now
                log(
                    "no running sessions, none updated recently; "
                    f"idle timer started ({idle_minutes} min)"
                )
            elif now - idle_since >= idle_minutes * 60:
                log(f"idle for {idle_minutes} min")
                record_run_metrics(port, password, started, "idle", store)
                stop_machine()
                return 0

        time.sleep(poll_seconds)
