"""OpenCode HTTP API calls through the local fly proxy (stdlib urllib only)."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from . import ui
from .config import ConfigError
from .errors import CommandError, diagnose_api
from .fly import Runner, proxy_up


def _base(r: Runner) -> str:
    return f"http://127.0.0.1:{r.cfg.port}"


def _auth(password: str) -> str:
    token = base64.b64encode(f"opencode:{password}".encode()).decode()
    return f"Basic {token}"


def _curl(r: Runner, method: str, path: str, body: dict | None) -> str:
    """Render the equivalent curl command for ``--dry-run`` (never leak the PW)."""
    url = f"{_base(r)}{path}"
    out = f'curl -sS -u "opencode:$OPENCODE_PASSWORD" -X {method} {url}'
    if body is not None:
        out += (
            " -H 'Content-Type: application/json' -d '"
            + json.dumps(body, separators=(",", ":"))
            + "'"
        )
    return out


def _as_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def request(r: Runner, method: str, path: str, *, body: dict | None = None) -> dict:
    """Perform an API call, or print its curl equivalent in ``--dry-run``."""
    if r.cfg.dry_run:
        print("[dry-run] " + _curl(r, method, path, body))
        r.log.write("api", f"{method} {path} (dry-run) :: {_curl(r, method, path, body)}")
        return {}
    url = f"{_base(r)}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": _auth(r.cfg.password or "")}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    r.log.write(
        "api", f"{method} {path} request body={json.dumps(body) if body is not None else ''}"
    )
    try:
        with ui.spinner(ui.api_label(method, path)):
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                status = resp.status
    except urllib.error.HTTPError as exc:
        detail = r.log.redact(exc.read().decode()[:300])
        r.log.write("api", f"{method} {path} -> HTTP {exc.code}: {detail}")
        raise CommandError(
            diagnose_api(
                method=method,
                path=path,
                url=url,
                status=exc.code,
                detail=detail,
                exc_reason=None,
                app=r.cfg.app,
                redact=r.log.redact,
            )
        ) from exc
    except urllib.error.URLError as exc:
        reason = str(exc.reason)
        r.log.write("api", f"{method} {path} -> unreachable: {reason}")
        raise CommandError(
            diagnose_api(
                method=method,
                path=path,
                url=url,
                status=None,
                detail="",
                exc_reason=reason,
                app=r.cfg.app,
                redact=r.log.redact,
            )
        ) from exc
    r.log.write("api", f"{method} {path} -> HTTP {status} ({len(raw)} bytes): {raw[:400]}")
    return json.loads(raw) if raw.strip() else {}


def create_session(r: Runner, *, title: str, directory: str) -> str:
    """POST /api/session and return the new session id."""
    body = {"location": {"directory": directory}, "title": title}
    data = request(r, "POST", "/api/session", body=body)
    if r.cfg.dry_run:
        return "<session-id>"
    sid = None
    if isinstance(data, dict):
        sid = (data.get("data") or {}).get("id") or data.get("id")
    if not sid:
        raise ConfigError("could not read session id from POST /api/session response")
    r.log.event("session created", sid=str(sid))
    return str(sid)


def prompt(r: Runner, text: str, *, title: str, directory: str) -> str:
    """Create a session and POST /api/session/{id}/prompt through the proxy."""
    with proxy_up(r):
        sid = create_session(r, title=title, directory=directory)
        request(r, "POST", f"/api/session/{sid}/prompt", body={"text": text})
        r.log.event("prompt sent", sid=sid)
        ui.settle()
        print(f"session: {sid}")
        return sid


def all_sessions(r: Runner, *, page_size: int = 200, max_pages: int = 1000) -> list[dict]:
    """GET /api/session with FULL cursor pagination (follows ``cursor.next``).

    Mirrors ``vm_tools.watch.all_sessions``: pages are requested with
    ``limit=<page_size>`` and followed via ``cursor.next`` (URL-quoted) until
    the cursor is exhausted or a page comes back empty. ``max_pages`` is a
    safety cap (1000 pages x 200 sessions); reaching it is logged, since a
    truncated list would silently break the grouped cost conservation.
    """
    sessions: list[dict] = []
    cursor: str | None = None
    for _ in range(max_pages):
        path = f"/api/session?limit={page_size}"
        if cursor:
            path += "&cursor=" + urllib.parse.quote(cursor, safe="")
        body = request(r, "GET", path)
        if r.cfg.dry_run:
            return sessions
        data = body.get("data") or []
        sessions.extend(data)
        cursor = (body.get("cursor") or {}).get("next")
        if not cursor or not data:
            return sessions
    r.log.event("session pagination cap reached", pages=max_pages, sessions=len(sessions))
    return sessions


def active_session_ids(r: Runner) -> set[str]:
    """Ids of the sessions with a running agent right now.

    ``GET /api/session/active`` answers ``{"data": {"<sid>": {"type":
    "running"}}}`` — the live truth; sessions missing from it are idle. A list
    shape is tolerated defensively.
    """
    body = request(r, "GET", "/api/session/active")
    if r.cfg.dry_run:
        return set()
    data = body.get("data") or {}
    if isinstance(data, dict):
        return {
            str(sid)
            for sid, entry in data.items()
            if not isinstance(entry, dict) or entry.get("type", "running") == "running"
        }
    if isinstance(data, list):
        return {str(s.get("id")) for s in data if isinstance(s, dict) and s.get("id")}
    return set()


def sessions(r: Runner, *, as_json: bool) -> None:
    """GET /api/session (fully paginated) and print a compact table (or raw JSON)."""
    with proxy_up(r):
        rows = all_sessions(r)
        if r.cfg.dry_run:
            return
        ui.settle()
        if as_json:
            print(json.dumps(rows, indent=2))
            return
        for s in rows:
            sid = s.get("id", "")
            title = s.get("title", "")
            directory = (s.get("location") or {}).get("directory", "")
            updated = (s.get("time") or {}).get("updated", "")
            cost = _as_float(s.get("cost"))
            print(f"{sid}  ${cost:.4f}  {directory}  {title}  (updated {updated})")
        if not rows:
            print("(no sessions)")


# --- single-session view: metadata + full conversation ----------------------

DEFAULT_TEXT_LIMIT = 600  # chars of message text shown per part unless --full


def _fmt_ms(value: object) -> str:
    """Epoch-ms timestamp -> 'YYYY-MM-DD HH:MM:SS UTC' ('?' on garbage)."""
    try:
        return datetime.fromtimestamp(
            float(value) / 1000, tz=timezone.utc  # type: ignore[arg-type]
        ).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"… [{len(text) - limit} more chars, --full to show]"


def session_meta(r: Runner, sid: str) -> dict:
    """GET /api/session/{sid} -> the session metadata object."""
    body = request(r, "GET", f"/api/session/{sid}")
    if r.cfg.dry_run:
        return {}
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else body


def all_messages(r: Runner, sid: str, *, max_pages: int = 100) -> list[dict]:
    """GET /api/session/{sid}/message with full cursor pagination.

    The API returns messages NEWEST-first; pages are followed via
    ``cursor.next`` (URL-quoted) until exhausted, a page comes back empty,
    or ``max_pages`` is hit (safety cap).
    """
    msgs: list[dict] = []
    cursor: str | None = None
    for _ in range(max_pages):
        path = f"/api/session/{sid}/message"
        if cursor:
            path += "?cursor=" + urllib.parse.quote(cursor, safe="")
        body = request(r, "GET", path)
        if r.cfg.dry_run:
            return msgs
        data = body.get("data") or []
        msgs.extend(data)
        cursor = (body.get("cursor") or {}).get("next")
        if not cursor or not data:
            break
    return msgs


def _print_text(text: str, *, full: bool, limit: int, indent: str) -> None:
    shown = text if full else _truncate(text, limit)
    for line in shown.splitlines() or [""]:
        print(f"{indent}{line}")


def _print_error(err: dict, *, full: bool, limit: int) -> None:
    status = err.get("status")
    head = f"ERROR {err.get('type', '?')}" + (f" (HTTP {status})" if status else "")
    msg = str(err.get("message", ""))
    print(f"   {head}: {msg if full else _truncate(msg, limit)}")


def _print_session_header(s: dict) -> None:
    loc = (s.get("location") or {}).get("directory", "")
    model = s.get("model")
    model_str = (
        f"{model.get('providerID')}/{model.get('id')}" if isinstance(model, dict) else "-"
    )
    tokens = s.get("tokens") or {}
    t = s.get("time") or {}
    print(f"session {s.get('id', '')}  title={s.get('title', '')!r}  dir={loc}")
    print(
        f"  outcome={s.get('outcome', '?')}  cost=${_as_float(s.get('cost')):.4f}  "
        f"model={model_str}  tokens in={tokens.get('input', 0)} out={tokens.get('output', 0)}"
    )
    print(
        f"  created={_fmt_ms(t.get('created'))}  updated={_fmt_ms(t.get('updated'))}  "
        f"busy={_fmt_ms(t.get('busy'))}  idle={_fmt_ms(t.get('idle'))}"
    )


def _print_message(m: dict, *, full: bool, limit: int) -> None:
    t = m.get("time") or {}
    created = _fmt_ms(t.get("created"))
    mtype = m.get("type", "?")
    if mtype == "user":
        print(f"== {m.get('id', '')}  user  {created}")
        _print_text(str(m.get("text") or ""), full=full, limit=limit, indent="   ")
        return
    if mtype == "assistant":
        model = m.get("model") or {}
        model_str = f"{model.get('providerID', '?')}/{model.get('id', '?')}"
        print(
            f"== {m.get('id', '')}  assistant  agent={m.get('agent', '?')}  "
            f"model={model_str}  finish={m.get('finish', '-')}  {created}"
        )
        if m.get("cost") is not None:
            tokens = m.get("tokens") or {}
            print(
                f"   cost=${_as_float(m.get('cost')):.4f}  "
                f"tokens in={tokens.get('input', 0)} out={tokens.get('output', 0)}"
            )
        for part in m.get("content") or []:
            ptype = part.get("type")
            if ptype in ("text", "reasoning"):
                print(f"   {ptype.upper()}:")
                _print_text(
                    str(part.get("text") or ""), full=full, limit=limit, indent="   "
                )
            elif ptype == "tool":
                state = part.get("state") or {}
                inp = state.get("input") or part.get("input") or {}
                inp_str = json.dumps(inp)
                if not full:
                    inp_str = _truncate(inp_str, 200)
                print(
                    f"   TOOL {part.get('name', '?')}  status={state.get('status', '?')}  "
                    f"input={inp_str}"
                )
        err = m.get("error")
        if isinstance(err, dict):
            _print_error(err, full=full, limit=limit)
        return
    # idle / system / anything else
    print(f"== {m.get('id', '')}  {mtype}  outcome={m.get('outcome', '-')}  {created}")
    err = m.get("error")
    if isinstance(err, dict):
        _print_error(err, full=full, limit=limit)


def _parse_range(spec: str, total: int) -> tuple[int, int]:
    """Parse a ``start:end`` range into 0-based slice bounds over ``total`` items.

    1-based and inclusive on both ends; an empty side means first/last
    (``":5"`` = first 5, ``"3:"`` = from the 3rd to the end, ``":"`` = all).
    Out-of-bounds values are clamped.
    """
    lo_s, _, hi_s = spec.partition(":")
    if ":" not in spec or spec.count(":") != 1:
        raise ConfigError(f"--range must be 'start:end' (each side optional), got {spec!r}")
    try:
        lo = 0 if lo_s.strip() == "" else int(lo_s) - 1  # 1-based -> 0-based
        hi = total if hi_s.strip() == "" else int(hi_s)
    except ValueError:
        raise ConfigError(
            f"--range parts must be integers or empty, got {spec!r}"
        ) from None
    if (lo_s.strip() and lo < 0) or (hi_s.strip() and hi < 1):
        raise ConfigError(f"--range is 1-based (start >= 1, end >= 1), got {spec!r}")
    lo = max(0, min(lo, total))
    hi = max(lo, min(hi, total))
    return lo, hi


def messages(
    r: Runner,
    sid: str,
    *,
    as_json: bool = False,
    full: bool = False,
    msg_range: str | None = None,
) -> None:
    """Print one session's metadata plus its conversation, oldest first."""
    with proxy_up(r):
        meta = session_meta(r, sid)
        msgs = all_messages(r, sid)
    if r.cfg.dry_run:
        return
    ui.settle()
    if as_json:
        print(json.dumps({"session": meta, "messages": msgs}, indent=2))
        return
    _print_session_header(meta)
    chrono = list(reversed(msgs))  # API order is newest-first
    total = len(chrono)
    if msg_range is not None:
        lo, hi = _parse_range(msg_range, total)
        chrono = chrono[lo:hi]
    print(f"-- {len(chrono)} of {total} messages (oldest first; --range start:end, --full) --")
    limit = 10**9 if full else DEFAULT_TEXT_LIMIT
    for m in chrono:
        _print_message(m, full=full, limit=limit)
